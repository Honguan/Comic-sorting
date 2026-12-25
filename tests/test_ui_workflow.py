import contextlib
import tempfile
import threading
import time
import tkinter as tk
import unittest
from pathlib import Path
from unittest import mock

from test_comic_sorting import comic
from queue_worker import Job
import ui_theme
from tk_support import SharedTkTestCase, wait_until


def detail_values(window):
    return "\n".join(str(value) for table in window.detail_tables.values()
                     for item in table.get_children() for value in table.item(item, 'values'))


class ThemeTests(unittest.TestCase):
    """Theme checks need only a themed Tk root, not the whole application window."""

    def setUp(self):
        self.root = tk.Tk()
        self.root.withdraw()
        ui_theme.apply_theme(self.root)
        self.addCleanup(self.root.destroy)

    def test_button_hover_press_and_disabled_feedback(self):
        style = tk.ttk.Style(self.root)
        for name in ('TButton', 'Accent.TButton'):
            button = tk.ttk.Button(self.root, style=name)
            button.event_generate('<Enter>')
            self.assertTrue(button.instate(['active']))
            normal = style.lookup(name, 'background')
            hover = style.lookup(name, 'background', ('active',))
            pressed = style.lookup(name, 'background', ('active', 'pressed'))
            self.assertEqual(len({normal, hover, pressed}), 3)
            button.event_generate('<Leave>')
            self.assertFalse(button.instate(['active']))
            self.assertEqual(style.lookup(name, 'background', ('disabled', 'active')),
                             style.lookup(name, 'background', ('disabled',)))
            called = mock.Mock()
            button.configure(command=called, state='disabled')
            button.invoke()
            called.assert_not_called()
            button.destroy()

    def test_interface_uses_10pt_jhenghei_ui(self):
        for name in ('TkDefaultFont', 'TkTextFont', 'TkHeadingFont'):
            named = tk.font.nametofont(name, root=self.root)
            self.assertEqual(named.cget('family'), 'Microsoft JhengHei UI')
            self.assertEqual(named.cget('size'), 10)

    def test_menus_draw_thin_separators(self):
        # borderWidth 1 makes Tk draw Windows menu separators as a thick sunken bar.
        menu = tk.Menu(self.root)
        self.addCleanup(menu.destroy)
        self.assertEqual(menu.winfo_pixels(menu.cget('borderwidth')), 0)

    def test_checkbuttons_use_check_mark_images_not_clam_cross(self):
        style = tk.ttk.Style(self.root)
        self.assertIn('Check.indicator', str(style.layout('TCheckbutton')))
        self.assertNotIn('Checkbutton.indicator', str(style.layout('TCheckbutton')))
        images = self.root._checkbox_images
        self.assertEqual(len({str(image) for image in images.values()}), len(images))
        self.assertEqual(images['on'].width(), images['off'].width())


class WorkflowTests(SharedTkTestCase):
    def test_status_batch_updates_controls_and_counts_once(self):
        q = self.app.translation_queue
        q.jobs = [Job(self.folder / f'Chapter {i}', 'translate') for i in range(3)]
        q.active_jobs = tuple(q.jobs)
        q.render()
        for index in range(3):
            q.events.put(('status', index, 'failed', 'synthetic failure'))
        with mock.patch.object(q, 'update_controls', wraps=q.update_controls) as controls, \
                mock.patch.object(q, 'update_summary', wraps=q.update_summary) as summary:
            q.poll()
        self.assertEqual(controls.call_count, 1)
        self.assertEqual(summary.call_count, 1)
        self.assertIn('失敗 3', q.summary.get())

    def test_failed_event_handler_stops_the_queue_but_keeps_polling(self):
        q = self.app.translation_queue
        q.jobs = [Job(self.folder / 'Chapter 1', 'translate')]
        q.active_jobs = tuple(q.jobs)
        q.events.put(('status', 5, 'failed', 'no such job'))
        self.addCleanup(q.stop.clear)
        with mock.patch.object(self.app.root, 'after') as after, self.assertRaises(IndexError):
            q.poll()
        self.assertTrue(q.stop.is_set())
        after.assert_called_once_with(50, q.poll)

    def test_failed_library_event_handler_unlocks_the_library(self):
        self.app.set_manga_busy(True)
        self.app.events.put(('cleanup_error', OSError('disk')))
        with mock.patch('tkinter.messagebox.showerror', side_effect=RuntimeError('dialog failed')), \
                self.assertRaises(RuntimeError):
            self.app.poll_events()
        self.assertFalse(self.app.manga_busy)

    def test_settings_offer_native_interface(self):
        from tkinter import ttk
        q = self.app.translation_queue
        widgets, labels = [self.app.settings_tab, self.app.queue_tab], []
        while widgets:
            widget = widgets.pop()
            widgets.extend(widget.winfo_children())
            if isinstance(widget, ttk.Button):
                labels.append(str(widget['text']))
        self.assertNotIn('編輯設定檔', labels)
        self.assertIn('開啟原生設定介面', labels)
        self.assertIn('開啟紀錄資料夾', labels)
        command = ['python.exe', '-u', '-m', 'ballontranslator', '--config', 'native.json']
        with mock.patch.object(q, 'command', return_value=(command, self.folder, {})), \
                mock.patch('translation_queue.subprocess.Popen') as launch:
            launch.return_value.poll.return_value = None
            q.open_settings()
            q.open_settings()
        launch.assert_called_once_with(command, cwd=self.folder, env={}, creationflags=mock.ANY)
        with mock.patch.object(self.app, 'save_settings', return_value=True), \
                mock.patch.object(self.root, 'destroy') as close:
            self.app.close()
        close.assert_called_once()

    def test_parallel_progress_keeps_both_chapters_visible(self):
        q = self.app.translation_queue
        q.jobs = [Job(self.folder / 'Manga/Chapter 1', 'translate'),
                  Job(self.folder / 'Manga/Chapter 2', 'translate')]
        q.active_jobs = tuple(q.jobs)
        q.render()
        for phase, index, total in [('translate', 0, 10), ('prepare', 1, 20)]:
            q.events.put(('phase_event', phase, ('status', index, 'running', '')))
            q.events.put(('phase_event', phase, ('bt_reset', total, {})))
            if phase == 'translate':
                q.events.put(('phase_event', phase, ('bt_progress', 'Translation', 50, 5, 10, '1s')))
        q.poll()
        self.assertEqual(q.bt_progress['Translation'][:3], (50, 5, 10))
        self.assertEqual(q.bt_progress['OCR'][2], 20)
        self.assertEqual(q.label.get(), '前處理：Chapter 2｜翻譯：Chapter 1')
        self.assertEqual(q.tree.set(str(id(q.jobs[1])), 'status'), '前處理中')
        # Export and upload of the translated chapter show on the status line, not as another bar.
        for event, label in [(('stage', '匯出', 40), '前處理：Chapter 2｜翻譯：Chapter 1（匯出 40%）'),
                             (('stage', '上傳', 0), '前處理：Chapter 2｜翻譯：Chapter 1（上傳 GCS）'),
                             (('stage', '上傳', 100), '前處理：Chapter 2｜翻譯：Chapter 1')]:
            q.events.put(('phase_event', 'translate', event))
            q.poll()
            self.assertEqual(q.label.get(), label)
            self.assertFalse(q.stage.winfo_ismapped())

    def test_failure_summary_updates_from_events(self):
        q = self.app.translation_queue
        q.jobs = [Job(self.folder / 'Chapter 1', 'translate'),
                  Job(self.folder / 'Chapter 2', 'translate', 'blocked')]
        q.active_jobs = tuple(q.jobs)
        q.render()
        q.events.put(('status', 0, 'failed', 'timeout'))
        q.poll()
        self.assertIn('｜失敗 1', q.summary.get())
        q.events.put(('status', 0, 'prepared', ''))
        q.poll()
        self.assertNotIn('失敗', q.summary.get())

    def test_retry_restores_valid_preprocessing(self):
        from comic_core import load_json
        from queue_markers import mark_prepared
        q = self.app.translation_queue
        path = self.folder / 'Prepared/Chapter 1'
        path.mkdir(parents=True)
        (path / 'inpainted').mkdir()
        for name in ('1.png', '2.png'):
            (path / name).write_bytes(b'source')
            (path / 'inpainted' / name).write_bytes(b'inpainted')
        mark_prepared(path, [path / '1.png', path / '2.png'])
        q.jobs = [Job(path, 'translate', 'failed', 'timeout'),
                  Job(path, 'cleanup', 'failed', 'error')]
        q.render()
        q.retry()
        self.assertEqual([j.status for j in q.jobs], ['prepared', 'pending'])
        self.assertTrue(all(j.error == '' for j in q.jobs))
        self.assertEqual(load_json(self.settings, {})['bt_jobs'][0]['status'], 'prepared')
        self.assertEqual(q.tree.set(str(id(q.jobs[0])), 'status'), '待翻譯')
        self.assertFalse(q.running)
        (path / '1.png').write_bytes(b'changed source')
        q.jobs[0].status = 'failed'
        q.tree.selection_set(str(id(q.jobs[0])))
        q.retry()
        self.assertEqual(q.jobs[0].status, 'pending')

    def test_parallel_queue_restores_prepared_jobs_and_starts_export_jobs(self):
        q = self.app.translation_queue
        q.jobs = [Job(self.folder / 'Manga/Chapter 1', 'translate', 'prepared'),
                  Job(self.folder / 'Manga/Chapter 2', 'translate', 'skipped'),
                  Job(self.folder / 'Manga/Chapter 3', 'translate', 'done'),
                  Job(self.folder / 'Manga/Chapter 4', 'export')]
        q.render()
        q.update_controls()
        # The parallel queue runs export-only jobs in its translate worker, so they are start targets.
        self.assertEqual(q.start_targets(), (q.jobs[0], q.jobs[1], q.jobs[3]))
        self.assertEqual(str(q.start_button['state']), 'normal')
        self.assertEqual(q.start_button['text'], '開始執行')
        self.assertEqual(q.settings()['bt_workflow'], 'parallel')
        self.assertTrue(self.app.save_settings())
        from comic_core import load_json
        settings = load_json(self.settings, {})
        self.assertEqual(settings['bt_workflow'], 'parallel')
        self.assertEqual(settings['bt_jobs'][0]['status'], 'prepared')

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.folder = Path(self.temp.name).resolve()
        self.settings = self.folder / "settings.json"
        self.patch = mock.patch.object(comic, "settings_path", return_value=self.settings)
        self.patch.start()
        self.root = self.new_window()
        self.root.withdraw()
        self.app = comic.FileAggregatorApp(self.root)

    def tearDown(self):
        self.close_window(self.root)
        self.patch.stop()
        self.temp.cleanup()

    def test_direct_operations_notify_once_before_dialog_and_keep_results(self):
        app = self.app
        cases = [
            (('cleanup_done', (2, 3, [])), 'done'),
            (('cleanup_done', (2, 3, ['cleanup denied'])), 'failed'),
            (('cleanup_done', (2, 3, []), 0, 0, 3000), 'done'),
            (('cleanup_error', RuntimeError('cleanup denied')), 'failed'),
        ]
        for event, expected in cases:
            with self.subTest(event=event):
                events, poll = app.events, app.poll_events
                with mock.patch.object(app.translation_queue.notifications, 'send') as send, \
                     mock.patch.object(app, 'load_folders'), \
                     mock.patch.object(comic.messagebox, 'showinfo', side_effect=lambda *a, **k: self.assertTrue(send.called)), \
                     mock.patch.object(comic.messagebox, 'showwarning', side_effect=lambda *a, **k: self.assertTrue(send.called)), \
                     mock.patch.object(comic.messagebox, 'showerror', side_effect=lambda *a, **k: self.assertTrue(send.called)):
                    events.put(event)
                    poll()
                    send.assert_called_once()
                    self.assertEqual(send.call_args.args[0], expected)
                    self.assertEqual(send.call_args.args[3], 4 if expected == 'failed' else 3)
                    self.assertTrue(events.empty())
        with mock.patch.object(app.translation_queue.notifications, 'send', side_effect=RuntimeError('notification failed')), \
             mock.patch.object(app, 'load_folders'), mock.patch.object(comic.messagebox, 'showinfo') as info:
            app.events.put(('cleanup_done', (2, 3, [])))
            app.poll_events()
            info.assert_called_once()
            self.assertFalse(app.manga_busy)

    def test_refresh_series_updates_only_touched_series_without_full_scan(self):
        first = self.chapter('Chapter 1')
        base = first.parents[1]
        self.app.base_path.set(str(base))
        self.app.load_folders()
        wait_until(self.root, lambda: not self.app.manga_busy and self.app.scan_data, 10, 'library scan')
        (first.parent / 'Chapter 2' / 'result').mkdir(parents=True)
        (first.parent / 'Chapter 2' / 'result' / '1.png').write_bytes(b'image')
        with mock.patch.object(self.app, 'scan_folder_data', side_effect=AssertionError('full scan')):
            self.app.refresh_series({first.parent})
            wait_until(self.root, lambda: not self.app.manga_busy, 10, 'series refresh')
        self.assertEqual([item[1] for item in self.app.folders], ['Chapter 1', 'Chapter 2'])
        with mock.patch.object(self.app, 'load_folders') as full:
            self.app.base_path.set(str(self.folder))
            self.app.refresh_series({first.parent})
        full.assert_called_once()  # Library path changed since the last scan.
        q = self.app.translation_queue
        q.active_jobs = (Job(first, 'translate', 'done'), Job(first.parent / 'Chapter 2', 'export', 'done'))
        q.running = True
        with mock.patch.object(self.app, 'refresh_series') as refresh:
            q.finish_run()
        refresh.assert_called_once_with({first.parent})
        self.assertFalse(q.running)
        q.running = True
        self.app.set_manga_busy(True)
        with mock.patch.object(q, 'render', side_effect=RuntimeError('render failed')), \
                mock.patch.object(q, 'stop') as stop, self.assertRaises(RuntimeError):
            stop.is_set.return_value = True
            q.active_jobs = (Job(first, 'translate', 'cancelled'),)
            q.finish_run()
        self.assertFalse(q.running)
        self.assertFalse(self.app.manga_busy)

    def test_quota_stop_schedules_resume_of_remaining_jobs(self):
        from datetime import datetime
        q = self.app.translation_queue
        first, second = self.chapter('Chapter 1'), self.chapter('Chapter 2')
        quota_error = 'Codex turn failed: You have hit your usage limit'
        quota, waiting = Job(first, 'translate', 'failed', quota_error), Job(second, 'translate')
        done = Job(first.parent / 'Chapter 3', 'translate', 'done')
        self.addCleanup(q.scheduler.entries.clear)
        for hours, expected in (('0', 0), ('2.5', 1)):
            quota.status, quota.error = 'failed', quota_error
            q.quota_resume_hours.set(hours)
            q.active_jobs = (quota, waiting, done)
            q.running = True
            with mock.patch.object(self.app, 'refresh_series'), mock.patch.object(q, 'notify_run') as notify:
                q.finish_run()
            self.assertEqual(len(q.scheduler.entries), expected)
            # The ntfy summary carries the account outcome as its title, and whether the queue continues.
            notify.assert_called_once_with(q.label.get(), bool(expected))
        entry = q.scheduler.entries[0]
        self.assertEqual([job for job, _ in entry['jobs']], [quota, waiting])
        self.assertEqual(quota.status, 'pending')
        self.assertAlmostEqual((entry['due'] - datetime.now()).total_seconds(), 2.5 * 3600, delta=5)
        self.assertIn('自動續跑', q.label.get())

    def test_quota_stop_with_several_workers_resumes_every_interrupted_chapter(self):
        q = self.app.translation_queue
        quota_error = 'Codex turn failed: You have hit your usage limit'
        jobs = (Job(self.chapter('Chapter 1'), 'translate', 'failed', quota_error),
                Job(self.chapter('Chapter 2'), 'translate', 'cancelled', '已停止'),
                Job(self.chapter('Chapter 3'), 'translate', 'cancelled', '已停止'),
                Job(self.chapter('Chapter 4'), 'translate'))
        self.addCleanup(q.scheduler.entries.clear)
        self.addCleanup(q.stop.clear)
        q.quota_resume_hours.set('1')
        q.active_jobs = jobs
        q.running = True
        q.stop.set()  # The quota failure stopped the other workers.
        with mock.patch.object(self.app, 'refresh_series'):
            q.finish_run()
        self.assertEqual([job.status for job in jobs], ['pending'] * 4)
        self.assertEqual([job for job, _ in q.scheduler.entries[0]['jobs']], list(jobs))

    def test_quota_switches_to_the_next_account_and_resumes_at_once(self):
        from datetime import datetime
        q = self.app.translation_queue
        self.addCleanup(q.scheduler.entries.clear)
        A, B = self.signed_in_accounts()
        quota_error = 'Codex turn failed: You have hit your usage limit'
        jobs = (Job(self.chapter('Chapter 1'), 'translate'), Job(self.chapter('Chapter 2'), 'translate'))
        for run_account, expected, delay in ((A, B, 0), (B, '', 0), ('', '', 2)):
            with self.subTest(run_account=run_account):
                q.scheduler.entries.clear()
                jobs[0].status, jobs[0].error = 'failed', quota_error
                q.quota_resume_hours.set('2')
                q.active_jobs, q.running, q.run_account = jobs, True, run_account
                q.run_accounts, q.job_slots = [q.run_account], {}
                with mock.patch.object(self.app, 'refresh_series'):
                    q.finish_run()
                # The last run used the default account after A and B were both used up.
                self.assertEqual(q.active_account, expected)
                self.assertIn(run_account, q.account_limits)
                entry = q.scheduler.entries[0]
                self.assertAlmostEqual((entry['due'] - datetime.now()).total_seconds(), delay * 3600, delta=5)
                self.assertEqual([job for job, _ in entry['jobs']], list(jobs))
        self.assertIn('自動續跑', q.label.get())
        self.assertTrue(self.app.save_settings())
        from comic_core import load_json
        saved = load_json(self.settings, {})
        self.assertEqual(saved['bt_accounts'], [dict(dir=A, name='a@example.com'), dict(dir=B, name='b@example.com')])
        self.assertEqual(set(saved['bt_account_limits']), {'', A, B})
        q.render_accounts()
        self.assertIn('額度用完', q.account_tree.set('account:' + A, 'status'))

    def test_quota_on_one_translator_marks_only_its_account_and_continues(self):
        from datetime import datetime
        q = self.app.translation_queue
        self.addCleanup(q.scheduler.entries.clear)
        A, B = self.signed_in_accounts()
        quota_error = 'Codex turn failed: You have hit your usage limit'
        jobs = (Job(self.chapter('Chapter 1'), 'translate'), Job(self.chapter('Chapter 2'), 'translate', 'failed', quota_error))
        q.quota_resume_hours.set('2')
        q.active_jobs, q.running, q.run_account = jobs, True, ''
        q.run_accounts, q.job_slots = ['', A, B], {1: 1}  # Chapter 2 ran on the second translator, signed in as A.
        with mock.patch.object(self.app, 'refresh_series'):
            q.finish_run()
        self.assertEqual(set(q.account_limits), {A})
        self.assertEqual(q.active_account, '')  # The first translator's account still has quota.
        self.assertEqual(jobs[1].status, 'pending')
        entry = q.scheduler.entries[0]
        self.assertAlmostEqual((entry['due'] - datetime.now()).total_seconds(), 0, delta=5)
        self.assertIn('a@example.com', q.label.get())

    def test_a_pressed_pause_keeps_a_quota_stop_from_resuming_by_itself(self):
        q = self.app.translation_queue
        self.addCleanup(q.scheduler.entries.clear)
        self.signed_in_accounts()
        job = Job(self.chapter('Chapter 1'), 'translate', 'failed', 'Codex turn failed: You have hit your usage limit')
        q.quota_resume_hours.set('2')
        q.active_jobs, q.running, q.run_account = (job,), True, ''
        q.run_accounts, q.job_slots = [''], {}
        q.pause_requested.set()
        with mock.patch.object(self.app, 'refresh_series'):
            q.finish_run()
        self.assertEqual(q.scheduler.entries, [])
        self.assertFalse(q.pause_requested.is_set())
        self.assertEqual(job.status, 'pending')
        self.assertIn('佇列已停止', q.label.get())

    def test_full_disk_names_the_reason_and_keeps_the_chapter_waiting(self):
        q = self.app.translation_queue
        job = Job(self.chapter('Chapter 1'), 'translate', 'failed', '[Errno 28] No space left on device')
        for jobs, left_out, text in (((job,), 0, '佇列已停止'), ((), 3, '3 章')):
            with self.subTest(left_out=left_out):
                q.active_jobs, q.running, q.space_left_out = jobs, True, left_out
                with mock.patch.object(self.app, 'refresh_series'), mock.patch.object(q, 'notify_run') as notify:
                    q.finish_run()
                self.assertIn('磁碟空間不足', q.label.get())
                self.assertIn(text, q.label.get())
                notify.assert_called_once_with(q.label.get(), False)
        self.assertEqual(job.status, 'pending')
        q.space_left_out = 0

    def signed_in_accounts(self):
        """Two added accounts plus the BT config's own, all signed in (BT's credential file exists)."""
        q = self.app.translation_queue
        q.config.set(str(self.folder / 'bt' / 'config.json'))
        folders = [str(self.folder / 'bt' / name) for name in ('', 'accounts/a', 'accounts/b')]
        for folder in folders:
            (Path(folder) / 'codex').mkdir(parents=True, exist_ok=True)
            (Path(folder) / 'codex' / 'http-auth.json').write_text('{}')
        q.accounts.update({folders[1]: 'a@example.com', folders[2]: 'b@example.com'})
        self.addCleanup(lambda: [q.accounts.pop(key, None) for key in folders[1:]])
        self.addCleanup(q.account_limits.clear)
        return folders[1:]

    def test_signed_out_account_is_skipped_and_auth_failure_switches_account(self):
        q = self.app.translation_queue
        A, B = self.signed_in_accounts()
        self.addCleanup(q.scheduler.entries.clear)
        (self.folder / 'bt' / 'codex' / 'http-auth.json').unlink()  # Signed out in BT itself.
        auth_error = 'BT [ERROR  ] codex_account:show_codex_sign_in_required:26 - Sign in with ChatGPT to use Codex.'
        quota_error = 'Codex turn failed: You have hit your usage limit'
        jobs = (Job(self.chapter('Chapter 1'), 'translate', 'failed', quota_error), Job(self.chapter('Chapter 2'), 'translate'))
        q.quota_resume_hours.set('2')
        q.active_jobs, q.running, q.run_account = jobs, True, B
        q.run_accounts, q.job_slots = [q.run_account], {}
        with mock.patch.object(self.app, 'refresh_series'):
            q.finish_run()
        self.assertEqual(q.active_account, A)  # The signed-out default account is passed over.
        q.render_accounts()
        self.assertIn('未登入', q.account_tree.set('account:', 'status'))
        # A then reports its login invalid: it is marked, and nothing usable is left but B's quota wait.
        q.scheduler.entries.clear()
        jobs[0].status, jobs[0].error = 'failed', auth_error
        q.active_jobs, q.running, q.run_account = jobs, True, A
        q.run_accounts, q.job_slots = [q.run_account], {}
        with mock.patch.object(self.app, 'refresh_series'):
            q.finish_run()
        self.assertEqual(q.account_limits[A], 'relogin')
        self.assertEqual(q.scheduler.entries, [])
        self.assertEqual(jobs[0].status, 'pending')
        self.assertIn('登入失效，請重新登入', q.label.get())
        q.account_tree.selection_set('account:' + A)
        q.use_account()
        self.assertNotIn(A, q.account_limits)

    def test_finished_quota_wait_clears_and_choosing_an_account_clears_its_wait(self):
        from datetime import datetime, timedelta
        q = self.app.translation_queue
        A, B = self.signed_in_accounts()
        q.account_limits[A] = (datetime.now() - timedelta(minutes=1)).isoformat(timespec="minutes")
        q.account_limits[B] = (datetime.now() + timedelta(hours=1)).isoformat(timespec="minutes")
        q.render_accounts()
        self.assertEqual(q.account_tree.set('account:' + A, 'status'), '可用')
        self.assertNotIn(A, q.account_limits)
        self.assertIsNotNone(q.account_after)  # Redraws when B's wait ends.
        q.account_tree.selection_set('account:' + B)
        q.use_account()
        self.assertNotIn(B, q.account_limits)
        self.assertIsNone(q.account_after)

    def test_worker_rows_show_each_translating_chapter(self):
        q = self.app.translation_queue
        q.active_jobs = (Job(self.chapter('Chapter 1'), 'translate'), Job(self.chapter('Chapter 2'), 'translate'))
        q.show_worker_rows(2)
        for event in (('phase_event', 'translate', ('status', 0, 'running', ''), 0),
                      ('phase_event', 'translate', ('status', 1, 'running', ''), 1),
                      ('phase_event', 'translate', ('bt_progress', 'Translation', 40, 4, 10, '00:30'), 0),
                      ('phase_event', 'translate', ('status', 1, 'done', ''), 1)):
            q.events.put(event)
        with mock.patch.object(self.root, 'after'):
            q.process_events()
        texts = [row['text'].get() for row in q.worker_rows]
        self.assertEqual(texts[0].split('｜')[:2], ['Chapter 1', '4/10 頁'])
        self.assertEqual(texts[1], 'Chapter 2｜完成')
        self.assertEqual(q.worker_rows[0]['bar']['value'], 40)
        self.assertIn('1/2 個', q.bt_labels['Translation'].get())
        q.show_worker_rows(1)
        self.assertEqual(q.worker_rows, [])

    def test_translate_worker_setting_defaults_to_one_and_resets_invalid_values(self):
        q = self.app.translation_queue
        self.assertEqual(q.settings()['bt_translate_workers'], 1)
        q.translate_workers.set('3')
        self.assertTrue(self.app.save_settings())
        from comic_core import load_json
        self.assertEqual(load_json(self.settings, {})['bt_translate_workers'], 3)
        for value, expected in (('0', 1), ('abc', 1), ('2.5', 1), ('5', 3), ('99', 3)):
            with self.subTest(value=value), self.assertLogs('comic_sorting', 'WARNING') as logs:
                q.translate_workers.set(value)
                self.assertEqual(q.settings()['bt_translate_workers'], expected)
                self.assertEqual(q.translate_workers.get(), str(expected))
                self.assertIn('translate_workers_invalid', logs.output[0])

    def test_horizontal_scrollbars_show_only_when_lists_overflow(self):
        self.root.geometry('1024x780')
        self.root.deiconify()
        self.root.update()
        for tree in (self.app.folder_tree, self.app.translation_queue.tree):
            bar = next(child for child in tree.master.winfo_children()
                       if isinstance(child, tk.ttk.Scrollbar) and str(child.cget('orient')) == 'horizontal')
            self.assertEqual(tree.xview(), (0.0, 1.0))
            self.assertFalse(bar.winfo_ismapped())
            update = ui_theme.autohide(bar)
            update('0.0', '0.5')
            self.root.update()
            self.assertTrue(bar.winfo_ismapped())
            update('0.0', '1.0')
            self.root.update()
            self.assertFalse(bar.winfo_ismapped())

    def test_truncated_tree_names_show_full_text_on_hover(self):
        self.root.geometry('1024x780')
        self.root.deiconify()
        self.root.update()
        tree = self.app.folder_tree
        tree.delete(*tree.get_children())
        long_name = '1. ' + '很長的漫畫名稱' * 12
        long_item, short_item = tree.insert('', 'end', text=long_name), tree.insert('', 'end', text='2. 短')
        self.root.update()
        tip = self.app.folder_tooltip
        for item, expected in ((long_item, long_name), (short_item, None)):
            x, y, _width, height = tree.bbox(item, '#0')
            tree.event_generate('<Motion>', x=x + 30, y=y + height // 2)
            self.assertEqual(tip.item, item)
            if expected is None:
                self.assertIsNone(tip.after)
                continue
            self.assertIsNotNone(tip.after)
            tip.show(0, 0)
            self.assertEqual(tip.tip.winfo_children()[0].cget('text'), expected)
            tree.event_generate('<Leave>')
            self.assertIsNone(tip.tip)
            self.assertIsNone(tip.item)

    def test_retry_failures_selects_only_failed_and_warning_without_starting(self):
        q = self.app.translation_queue
        statuses = ('done', 'failed', 'done_warning', 'pending', 'cancelled', 'blocked')
        q.jobs = [Job(self.folder / str(i), 'cleanup', status=status, error='original')
                  for i, status in enumerate(statuses)]
        q.render()
        q.update_controls()
        with mock.patch.object(q, 'start') as start:
            q.run_action('重試')
            start.assert_not_called()
        self.assertEqual([j.status for j in q.jobs], ['done', 'pending', 'pending', 'pending', 'cancelled', 'blocked'])
        self.assertEqual(q.selected_job_ids(), {str(id(q.jobs[1])), str(id(q.jobs[2]))})
        self.assertEqual([j.error for j in q.jobs], ['original', '', '', 'original', 'original', 'original'])
        self.assertFalse(q.running)
        self.assertEqual(q.action_states['重試'], 'disabled')
        q.jobs[1].status = 'failed'
        q.running = True
        q.retry()
        self.assertEqual(q.jobs[1].status, 'failed')
        q.running = False

    def test_retranslate_turns_selected_export_jobs_into_fresh_translations(self):
        from queue_markers import TRANSLATED
        q = self.app.translation_queue
        chapters = [self.chapter(f'Chapter {i}') for i in (1, 2, 3)]
        for chapter in chapters:
            (chapter / TRANSLATED).write_text('{}')
        q.jobs = [Job(chapters[0], 'export'), Job(chapters[1], 'export', status='done'),
                  Job(chapters[1], 'translate', status='done'), Job(chapters[2], 'export')]
        q.render()
        q.tree.selection_set(str(id(q.jobs[0])), str(id(q.jobs[1])))
        q.update_controls()
        self.assertEqual(q.action_states['重新翻譯'], 'normal')
        with mock.patch.object(q, 'start') as start:
            q.run_action('重新翻譯')
            start.assert_not_called()
        # Chapter 2's export job merges into its existing translate job, which runs again.
        self.assertEqual([(job.path, job.action, job.status) for job in q.jobs],
                         [(chapters[0], 'translate', 'pending'), (chapters[1], 'translate', 'pending'),
                          (chapters[2], 'export', 'pending')])
        self.assertEqual([(chapter / TRANSLATED).exists() for chapter in chapters], [False, False, True])
        q.running = True
        q.tree.selection_set(str(id(q.jobs[2])))
        q.retranslate()
        self.assertEqual(q.jobs[2].action, 'export')  # never while running
        q.running = False

    def test_requeue_respects_selection_and_only_explicit_single_done(self):
        q = self.app.translation_queue
        q.jobs = [Job(self.folder / series / str(i), 'cleanup', status=status)
                  for i, (series, status) in enumerate((('A', 'done'), ('A', 'failed'), ('B', 'failed')))]
        q.render()
        ids = [str(id(j)) for j in q.jobs]
        q.tree.selection_set('series:' + str(self.folder / 'A'))
        q.retry()
        self.assertEqual([j.status for j in q.jobs], ['done', 'pending', 'failed'])
        q.tree.selection_set(ids[0], ids[2])
        q.retry()
        self.assertEqual([j.status for j in q.jobs], ['done', 'pending', 'pending'])
        q.tree.selection_set(ids[0])
        q.update_controls()
        self.assertEqual(q.action_states['重試'], 'normal')
        q.retry()
        self.assertEqual(q.jobs[0].status, 'pending')
        self.assertFalse(q.running)

    def wait_counts(self, q):
        wait_until(self.root, lambda: not q.counting, 3, 'not q.counting')

    def test_failed_scan_restores_visible_source_and_blocks_edited_path(self):
        chapter = self.chapter('Chapter 1')
        base = chapter.parent.parent
        self.app.base_path.set(str(base))
        self.app.apply_scan_data(base, self.app.scan_folder_data(base))
        other = self.folder / 'other'
        other.mkdir()
        self.app.base_path.set(str(other))
        with mock.patch.object(comic.messagebox, 'showwarning'), mock.patch.object(comic.threading, 'Thread') as worker:
            self.app.confirm_cleanup()
            worker.assert_not_called()
        self.app.scan_events.put(('error', PermissionError('test')))
        with mock.patch.object(comic.messagebox, 'showerror'):
            self.app.poll_scan_events()
        self.assertEqual(self.app.base_path.get(), str(base))
        self.assertEqual(self.app.scan_data[0], base)

    def test_queue_checkpoint_failure_never_starts_second_job(self):
        from comic_core import load_json
        q = self.app.translation_queue
        self.app.komga_path.set(str(self.folder / 'Komga'))
        for fail_at in ('settings', 'history'):
            q.jobs = [Job(self.chapter(f'Checkpoint {fail_at} 1'), 'cleanup'), Job(self.chapter(f'Checkpoint {fail_at} 2'), 'cleanup')]
            q.render()
            save_settings, save_history = self.app.save_settings, q.save_history
            def settings():
                return False if fail_at == 'settings' and q.jobs[0].status == 'done' else save_settings()
            def history(*args, **kwargs):
                return False if fail_at == 'history' and q.jobs[0].status == 'done' else save_history(*args, **kwargs)
            with mock.patch.object(q, 'confirm_cleanup', return_value=True), mock.patch.object(q, 'notify_job'), mock.patch.object(q, 'notify_run'), \
                    mock.patch.object(self.app, 'save_settings', side_effect=settings), mock.patch.object(q, 'save_history', side_effect=history), \
                    mock.patch('queue_worker.clear_work_folders', return_value=(0, 0, [])) as clean:
                q.start()
                wait_until(self.root, lambda: not q.running, 4, 'not q.running')
                self.assertTrue(q.stop.is_set())
                self.assertEqual(clean.call_count, 1)
                self.assertEqual([j.status for j in q.jobs], ['done', 'pending'])
            self.assertTrue(load_json(self.settings, {})['bt_jobs'])

    def test_queue_count_cache_skips_disk_on_move_and_refreshes_on_rescan(self):
        q = self.app.translation_queue
        paths = [self.chapter('Chapter 1'), self.chapter('Chapter 2')]
        for path in paths:
            (path / '1.png').touch()
        q.add_paths(paths, 'translate')
        self.wait_counts(q)
        q.tree.selection_set(str(id(q.jobs[1])))
        with mock.patch('translation_queue.image_count', side_effect=AssertionError('must not read disk')):
            q.move(-1)
            q.render()
            self.assertFalse(q.counting)
        (paths[0] / '2.png').touch()
        q.render(refresh_counts=True)
        self.wait_counts(q)
        self.assertEqual(sum(q.pending_file_counts.values()), 3)

    def test_readding_a_job_recounts_pages_without_breaking_the_library(self):
        q = self.app.translation_queue
        path = self.chapter('Chapter 1')
        for name in ('1.png', '2.png'):
            (path / name).touch()
        base = path.parent.parent
        self.app.apply_scan_data(base, self.app.scan_folder_data(base))
        q.add_paths([path], 'translate')
        self.wait_counts(q)
        (path / '3.png').touch()
        q.add_paths([path], 'translate')
        self.wait_counts(q)
        self.assertEqual(q.count_cache[path], 3)
        self.app.apply_scan_data(*self.app.scan_data)
        self.assertEqual(self.app.chapter_page_counts[path], 2)

    def test_scan_page_index_shared_with_queue_and_rebuilt(self):
        q = self.app.translation_queue
        path = self.chapter('Chapter 1')
        for name in ('1.png', '2.jpg', '3.webp'):
            (path / name).touch()
        base = path.parent.parent
        self.app.apply_scan_data(base, self.app.scan_folder_data(base))
        self.assertEqual(self.app.chapter_page_counts[path], 3)
        q.jobs = [Job(path, 'translate')]
        with mock.patch('translation_queue.image_count', side_effect=AssertionError('index must avoid disk reads')):
            q.render(refresh_counts=True)
            self.wait_counts(q)
            self.assertEqual(q.count_cache[path], 3)
        (path / '3.webp').unlink()
        self.app.scan_events.put(('progress', 128))
        self.app.scan_events.put(('progress', 256))
        self.app.scan_events.put(('done', base, self.app.scan_folder_data(base)))
        self.app.poll_scan_events()
        self.wait_counts(q)
        self.assertEqual(q.count_cache[path], 2)
        (path / '3.webp').touch()
        q.jobs[0].status = 'failed'
        q.tree.selection_set(str(id(q.jobs[0])))
        q.retry()
        self.wait_counts(q)
        self.assertEqual(q.count_cache[path], 3)

    def test_readding_scanned_chapter_refreshes_its_page_index(self):
        q = self.app.translation_queue
        path = self.chapter('Chapter 1')
        (path / '1.png').touch()
        base = path.parent.parent
        self.app.apply_scan_data(base, self.app.scan_folder_data(base))
        q.add_paths([path], 'translate')
        self.wait_counts(q)
        self.assertEqual(q.count_cache[path], 1)
        (path / '2.png').touch()
        q.add_paths([path], 'translate')
        self.wait_counts(q)
        self.assertEqual(q.count_cache[path], 2)

    @contextlib.contextmanager
    def fake_sash_clock(self):
        """Drive the sash animation with a fake clock and captured after() callbacks, so no test waits in real time."""
        q = self.app.translation_queue
        clock, callbacks, handles = [100.0], {}, iter(range(10000))

        def schedule(_delay, callback):
            handle = str(next(handles))
            callbacks[handle] = callback
            return handle

        def advance(seconds=.016):
            clock[0] += seconds
            callbacks.pop(self.app.pane_zoom.after)()
            self.root.update_idletasks()  # Layout only: per-frame redraws made these tests slow.

        def finish():
            for _ in range(200):
                if self.app.pane_zoom.after is None:
                    return
                advance(.05)  # The damped step is exact for any frame length; long frames settle in fewer redraws.
            self.fail('sash animation did not settle')

        with mock.patch('pane_zoom.time.monotonic', side_effect=lambda: clock[0]), \
                mock.patch.object(self.root, 'after', side_effect=schedule), \
                mock.patch.object(self.root, 'after_cancel', side_effect=lambda handle: callbacks.pop(handle, None)):
            yield advance, finish

    def chapter(self, name):
        path = self.folder / "Comics" / "Series" / name
        (path / "result").mkdir(parents=True)
        (path / "result/1.png").write_bytes(b"image")
        return path

    def test_force_export_rebuilds_only_the_selected_chapter(self):
        import json
        q = self.app.translation_queue
        komga = self.folder / "Komga"
        komga.mkdir()
        self.app.komga_path.set(str(komga))
        first, second = self.chapter("Chapter 1"), self.chapter("Chapter 2")
        state = {f"Series/{p.name}": {"fingerprint": "f", "originalFingerprint": "o"} for p in (first, second)}
        (komga / ".comic-sorting-state.json").write_text(json.dumps(state), encoding="utf-8")
        q.jobs = [Job(first, "export", "done"), Job(second, "export", "done")]
        q.render()
        q.tree.selection_set(str(id(q.jobs[0])))
        q.update_controls()
        self.assertEqual(q.action_states["強制重新匯出"], "normal")
        with mock.patch.object(q, "retry") as retry:
            q.run_action("強制重新匯出")
        retry.assert_called_once_with()
        saved = json.loads((komga / ".comic-sorting-state.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["Series/Chapter 1"], {"originalFingerprint": "o"})
        self.assertEqual(saved["Series/Chapter 2"], {"fingerprint": "f", "originalFingerprint": "o"})

    def test_saved_sequential_workflow_still_runs_parallel(self):
        comic.save_json(self.settings, {"bt_workflow": "two_pass"})
        window = tk.Toplevel(self.root)
        app = comic.FileAggregatorApp(window)
        self.assertEqual(app.translation_queue.settings()["bt_workflow"], "parallel")

    def test_single_phase_workflows_run_only_translate_jobs(self):
        q = self.app.translation_queue
        q.jobs = [Job(self.chapter('Chapter 1'), 'translate'), Job(self.chapter('Chapter 2'), 'export'),
                  Job(self.chapter('Chapter 3'), 'cleanup')]
        q.export.set(True)
        q.cleanup.set(True)
        self.assertEqual(q.start_button.cget("text"), "開始執行")
        cases = (("只跑前處理", "prepare", "開始前處理"), ("只翻譯已前處理", "translate", "開始翻譯"),
                 ("前處理與翻譯並行", "parallel", "開始執行"))
        for label, mode, text in cases:
            with self.subTest(mode=mode):
                q.workflow_menu.invoke(label)
                self.assertEqual(q.settings()["bt_workflow"], mode)
                self.assertEqual(comic.load_json(self.settings, {})["bt_workflow"], mode)
                self.assertEqual(str(q.start_button.cget("text")), text)
                expected = ['translate', 'export', 'cleanup'] if mode == "parallel" else ['translate']
                self.assertEqual([job.action for job in q.start_targets()], expected)
                if mode == "prepare":
                    with mock.patch('translation_queue.messagebox.askyesno') as ask:
                        self.assertTrue(q.confirm_cleanup())
                    ask.assert_not_called()
        q.running = True
        q.update_controls()
        q.sync_menu(q.workflow_menu)
        self.assertEqual([q.workflow_menu.entrycget(i, "state") for i in range(3)], ["disabled"] * 3)
        self.assertEqual(q.workflow_menu.entrycget("排程啟動…", "state"), "normal")
        q.running = False
        q.sync_menu(q.workflow_menu)
        self.assertEqual([q.workflow_menu.entrycget(i, "state") for i in range(3)], ["normal"] * 3)

    def test_bad_gcs_bucket_points_to_settings_tab(self):
        komga = self.folder / "Komga"
        komga.mkdir()
        self.app.komga_path.set(str(komga))
        panel = self.app.gcs_upload
        panel.auto.set(True)
        panel.bucket.set("Bad Bucket!")
        q = self.app.translation_queue
        q.jobs = [Job(self.chapter('Chapter 1'), 'export')]
        self.app.work_tabs.select(self.app.queue_tab)
        with mock.patch('translation_queue.messagebox.showerror') as error:
            self.assertFalse(q.validate())
        error.assert_called_once()
        self.assertEqual(self.app.work_tabs.select(), str(self.app.gcs_tab))

    def test_gcs_window_uploads_selected_files_or_all(self):
        import os
        import time
        source = self.folder / "Komga"
        for rel, age in (("A/1.cbz", 3600), ("A/2.cbz", 3600), ("B/1.cbz", 0), (".comic-sorting-state.json", 3600)):
            path = source / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"x")
            os.utime(path, (time.time() - age, time.time() - age))
        panel = self.app.gcs_upload
        # Settings and the file list share the Cloud upload tab; there is no separate window.
        self.assertIs(panel.settings_box.master, self.app.gcs_tab)
        self.assertIs(panel.files.winfo_toplevel(), self.root)
        self.assertNotIn('試跑（不上傳）', [button.cget('text') for button in panel.buttons])
        self.app.komga_path.set(str(source))
        self.app.open_gcs()
        self.assertEqual(self.app.work_tabs.select(), str(self.app.gcs_tab))
        wait_until(self.root, lambda: panel.files.get_children(), 5, 'GCS file listing')
        self.assertEqual(panel.files.get_children(), ("A/1.cbz", "A/2.cbz", "B/1.cbz"))
        self.assertEqual(panel.files.set("B/1.cbz", "status"), "30 分鐘內修改，暫不上傳")
        self.assertTrue(panel.upload_selected_button.instate(["disabled"]))
        with mock.patch.object(panel, "start") as start:
            panel.files.selection_set(("A/2.cbz",))
            self.root.update()
            panel.upload_selected_button.invoke()
            panel.files.selection_set(("A/1.cbz", "A/2.cbz"))
            self.root.update()
            panel.upload_selected_button.invoke()
            panel.buttons[-1].invoke()
        self.assertEqual(start.call_args_list, [mock.call(False, {"A/2.cbz"}),
                                                mock.call(False, {"A/1.cbz", "A/2.cbz"}), mock.call(False)])

    def test_settings_tab_has_no_duplicate_toggles_and_gcs_saves_on_focus_out(self):
        texts = []
        def walk(widget):
            for child in widget.winfo_children():
                try:
                    texts.append(str(child.cget("text")))
                except tk.TclError:
                    pass
                walk(child)
        walk(self.app.settings_tab)
        self.assertNotIn("PNG/JPG 轉成 WebP", texts)
        self.assertNotIn("儲存設定", texts)
        self.assertFalse(any("立即上傳" in text or "本機來源" in text for text in texts))
        panel = self.app.gcs_upload
        entry = next(child for row in panel.settings_box.winfo_children() for child in row.winfo_children()
                     if child.winfo_class() == "TEntry")
        panel.bucket.set("another-bucket")
        entry.event_generate("<FocusOut>")
        self.assertEqual(comic.load_json(self.settings, {})["gcs_bucket"], "another-bucket")
        self.assertNotIn("gcs_source", comic.load_json(self.settings, {}))

    def test_queue_move_to_edges_preserves_order_selection_and_settings(self):
        import json
        q = self.app.translation_queue
        jobs = [Job(self.chapter(f'Chapter {i}'), 'export') for i in range(5)]
        q.jobs = jobs.copy()
        q.render()
        selected = [str(id(jobs[i])) for i in (1, 3)]
        q.tree.selection_set(selected)
        q.update_controls()
        q.run_action('移到最上')
        self.assertEqual(q.jobs, [jobs[i] for i in (1, 3, 0, 2, 4)])
        self.assertEqual(set(q.tree.selection()), set(selected))
        self.assertEqual(q.action_states['移到最上'], 'disabled')
        q.run_action('移到最下')
        self.assertEqual(q.jobs, [jobs[i] for i in (0, 2, 4, 1, 3)])
        saved = json.loads(self.settings.read_text(encoding='utf-8'))
        self.assertEqual([j['path'] for j in saved['bt_jobs']], [str(j.path) for j in q.jobs])
        self.assertEqual(q.action_states['移到最下'], 'disabled')
        before = q.jobs.copy()
        for running, busy in ((True, False), (False, True)):
            q.running, self.app.manga_busy = running, busy
            q.move(-1, to_edge=True)
            self.assertEqual(q.jobs, before)
        q.running = self.app.manga_busy = False
        q.tree.selection_set('series:' + str(jobs[0].path.parent))
        q.move(-1, to_edge=True)
        self.assertEqual(q.jobs, before)
        q.update_controls()
        self.assertEqual(q.action_states['移到最上'], 'disabled')
        self.assertEqual(q.action_states['移到最下'], 'disabled')
        other = Job(self.folder / 'Comics' / 'Other' / 'Chapter 1', 'export')
        q.jobs.insert(0, other)
        q.render()
        q.move(-1, to_edge=True)
        self.assertEqual(q.jobs, before + [other])
        q.move(1, to_edge=True)
        self.assertEqual(q.jobs, [other] + before)

    def test_queue_group_chapter_and_page_totals_include_completed(self):
        q = self.app.translation_queue
        first, second = self.chapter('Chapter 1'), self.chapter('Chapter 2-3')
        for path in (first, second):
            for number in range(1, 4):
                (path / f'{number}.png').touch()
        q.jobs = [Job(first, 'translate', 'done'), Job(first, 'export'),
                  Job(second, 'translate')]
        q.render()
        self.wait_counts(q)
        series = 'series:' + str(first.parent)
        root = 'path:' + str(first.parent.parent)
        for group in (series, root):
            self.assertEqual(q.tree.set(group, 'kind'), '1 單一｜1 整合')
            self.assertEqual(q.tree.set(group, 'pages'), '6 頁')
        self.assertEqual(q.tree.set(str(id(q.jobs[0])), 'pages'), '3 頁')
        self.assertEqual(q.tree.set(str(id(q.jobs[2])), 'pages'), '3 頁')
        q.search.set('Chapter 2')
        q.apply_queue_filter()
        self.assertEqual(q.tree.set(series, 'kind'), '0 單一｜1 整合')
        self.assertEqual(q.tree.set(series, 'pages'), '3 頁')
        q.count_cache[second] = None
        q.update_group_counts()
        self.assertIn('無法計數', q.tree.set(series, 'pages'))

    def test_context_menus_copy_manga_names_without_paths_or_duplicates(self):
        q = self.app.translation_queue
        paths = [self.chapter('Chapter 1'), self.chapter('Chapter 2')]
        base = self.folder / 'Comics'
        self.app.base_path.set(str(base))
        self.app.apply_scan_data(base, self.app.scan_folder_data(base))
        tree = self.app.folder_tree
        parent = tree.get_children()[0]
        for item in (parent, tree.get_children(parent)[0]):
            tree.selection_set(item)
            self.app.folder_context_menu.invoke('複製漫畫名稱')
            self.assertEqual(tree.clipboard_get(), 'Series')
        other = base / '另一部 Manga' / 'Chapter 3'
        q.jobs = [Job(path, 'export') for path in [*paths, other]]
        q.render()
        for selection in ([str(id(job)) for job in q.jobs], q.tree.get_children()):
            q.tree.selection_set(selection)
            q.context_menu.invoke('複製漫畫名稱')
            self.assertEqual(q.tree.clipboard_get(), 'Series\n另一部 Manga')
        q.tree.selection_set(())
        q.context_menu.invoke('複製漫畫名稱')
        self.assertEqual(q.tree.clipboard_get(), 'Series\n另一部 Manga')

    def test_enqueue_button_adds_library_selection_with_derived_action(self):
        app, q = self.app, self.app.translation_queue
        base = self.folder / "Comics"
        paths = []
        for number in (1, 5, 10, 30):
            path = base / "B" / "Series" / f"Chapter {number}"
            path.mkdir(parents=True)
            (path / "1.png").write_bytes(b"image")
            paths.append(path)
        (paths[2] / "result").mkdir()
        (paths[2] / "result/1.png").write_bytes(b"translated")  # already translated: export only
        app.base_path.set(str(base))
        app.apply_scan_data(base, app.scan_folder_data(base))
        parent = app.folder_tree.get_children()[0]
        app.folder_tree.item(parent, open=True)
        app.folder_tree.selection_set(app.folder_tree.get_children(parent)[1:3])
        app.on_tree_select()
        with mock.patch.object(q, "start") as start:
            app.enqueue_button.invoke()
            app.enqueue_button.invoke()
            self.assertEqual([(job.path, job.action) for job in q.jobs],
                             [(paths[1], "translate"), (paths[2], "export")])
            start.assert_not_called()
        q.running = True
        q.update_controls()
        for widget in (app.enqueue_button, *q.step_buttons.values()):
            self.assertTrue(widget.instate(["disabled"]), str(widget))
        q.running = False
        q.update_controls()
        self.assertFalse(app.enqueue_button.instate(["disabled"]))
        app.folder_tree.selection_set(())
        app.on_tree_select()
        self.assertTrue(app.enqueue_button.instate(["disabled"]))

    def test_dragging_library_selection_onto_queue_adds_it(self):
        from types import SimpleNamespace
        app, q, tree = self.app, self.app.translation_queue, self.app.folder_tree
        base = self.folder / "Comics"
        paths = []
        for number in (1, 2, 3):
            path = base / "Series" / f"Chapter {number}"
            path.mkdir(parents=True)
            (path / "1.png").write_bytes(b"image")
            paths.append(path)
        app.base_path.set(str(base))
        app.apply_scan_data(base, app.scan_folder_data(base))
        parent = tree.get_children()[0]
        tree.item(parent, open=True)
        chapters = tree.get_children(parent)
        self.root.deiconify()
        self.root.geometry("1200x800")
        self.root.update()
        x, y, _w, h = tree.bbox(chapters[0], "#0")
        x, y = x + _w // 2, y + h // 2

        def event(dx=0, state=0):
            return SimpleNamespace(x=x, y=y, x_root=1000 + dx, y_root=500, state=state)

        def drag(target, dx=40):
            app.begin_chapter_drag(event())
            app.drag_chapters(event(4))  # under the threshold: not a drag yet
            with mock.patch.object(self.root, "winfo_containing", return_value=target):
                app.drag_chapters(event(dx))
                self.assertEqual(str(tree.cget("cursor")), "plus" if target is q.tree else "no")
                app.drop_chapters(event(dx))
            self.assertEqual(str(tree.cget("cursor")), "")

        tree.selection_set(parent)
        self.assertEqual((app.selected_chapters(), app.selected_chapters(series=False)), (paths, []))
        tree.selection_set(chapters[:2])
        self.assertEqual(app.selected_chapters(series=False), paths[:2])
        with mock.patch.object(q, "start") as start:
            drag(tree)
            self.assertEqual(q.jobs, [])
            self.assertEqual(tree.selection(), chapters[:2])
            drag(q.tree)
            self.assertEqual([job.path for job in q.jobs], paths[:2])
            start.assert_not_called()
        app.begin_chapter_drag(event())
        app.drop_chapters(event())  # a plain click on a selected row still selects only that row
        self.assertEqual(tree.selection(), chapters[:1])

    def test_steps_after_export_follow_the_export_switch(self):
        q = self.app.translation_queue
        q.export.set(False)
        q.output_options_changed()
        for key in ("webp", "upload", "cleanup", "cleanup_result", "remove_series"):
            self.assertTrue(q.step_buttons[key].instate(["disabled"]), key)
        q.step_buttons["export"].invoke()
        self.assertTrue(q.export.get())
        for key in ("webp", "upload", "cleanup", "remove_series"):
            self.assertFalse(q.step_buttons[key].instate(["disabled"]), key)
        self.assertTrue(q.step_buttons["cleanup_result"].instate(["disabled"]))
        q.step_buttons["cleanup"].invoke()
        q.step_buttons["cleanup_result"].invoke()
        self.assertTrue(q.cleanup_result.get())
        q.step_buttons["export"].invoke()
        self.assertEqual((q.cleanup.get(), q.cleanup_result.get(), q.remove_series.get()), (False, False, False))
        self.assertFalse(comic.load_json(self.settings, {})["bt_export"])

    def test_applied_search_clears_safely_and_primary_add_uses_multi_selection(self):
        app, q = self.app, self.app.translation_queue
        base = self.folder / "Comics"
        paths = []
        for group in ("A", "B"):
            for number in (1, 2):
                path = base / group / "Series" / f"Chapter {number}"
                path.mkdir(parents=True)
                (path / "1.png").write_bytes(b"image")
                paths.append(path)
        app.base_path.set(str(base))
        app.apply_scan_data(base, app.scan_folder_data(base))
        app.search_text.set(str(base / "A" / "Series"))
        app.apply_filter()
        self.assertIsNone(app.search_after)
        self.assertEqual(len(app.folder_tree.get_children()), 1)
        app.select_all_chapters(base / "B" / "Series", base)
        self.assertEqual(app.search_text.get(), "")
        self.assertEqual(len(app.folder_tree.get_children()), 2)
        self.assertEqual(app.selected_chapters(), paths[2:])
        leaves = [item for parent in app.folder_tree.get_children() for item in app.folder_tree.get_children(parent)
                  if app.tree_items[item][1] in (paths[0], paths[3])]
        app.folder_tree.selection_set(leaves)
        app.on_tree_select()
        self.assertFalse(app.enqueue_button.instate(["disabled"]))
        app.enqueue_button.invoke()
        self.assertEqual({job.path for job in q.jobs}, {paths[0], paths[3]})
        app.folder_tree.selection_set(app.folder_tree.get_children())
        app.on_tree_select()
        with mock.patch("translation_queue.messagebox.showwarning") as warning:
            app.enqueue_button.invoke()
        warning.assert_not_called()
        self.assertEqual(sorted(job.path for job in q.jobs), sorted(paths))
        self.assertEqual(q.context_menu.entrycget(1, "label"), "重試")

    def test_long_cleanup_errors_are_shortened(self):
        with mock.patch.object(self.app.translation_queue.notifications, 'send') as send, \
                mock.patch.object(self.app, 'load_folders'), mock.patch.object(comic.messagebox, 'showerror') as shown:
            self.app.events.put(('cleanup_done', (0, 0, [f'error {i}' for i in range(500)]), 0, 0, 7))
            self.app.poll_events()
        for text in (shown.call_args.args[1], str(send.call_args)):
            self.assertIn('error 9', text)
            self.assertNotIn('error 10', text)
            self.assertIn('500', text)
            self.assertIn('保留 7 章', text)

    def test_adding_chapters_with_page_gaps_warns_and_still_queues_them(self):
        q = self.app.translation_queue
        gap, whole = self.chapter('Chapter 1'), self.chapter('Chapter 2')
        for path, pages in ((gap, '1 2 4'), (whole, '1 2 3')):
            (path / 'result/1.png').unlink()
            for page in pages.split():
                (path / f'0{page}.png').write_bytes(b'source')
        with mock.patch('translation_queue.messagebox.showwarning') as warning:
            q.add_paths([whole])
            warning.assert_not_called()
            q.add_paths([gap, whole])
        warning.assert_called_once()
        self.assertIn('Chapter 1：第 3 頁', warning.call_args.args[1])
        self.assertNotIn('Chapter 2', warning.call_args.args[1])
        self.assertEqual({job.path for job in q.jobs}, {gap, whole})

    def test_multi_selection_asks_before_translating_exported_chapters_again(self):
        from comic_core import export_chapter, save_json, clear_work_folders
        q, output = self.app.translation_queue, self.folder / 'Komga'
        self.app.komga_path.set(str(output))
        fresh, exported = self.chapter('Chapter 1'), self.chapter('Chapter 2')
        for path in (fresh, exported):
            (path / '1.png').write_bytes(b'source')
        (fresh / 'result/1.png').unlink()
        state = {}
        export_chapter(exported.parent, exported, output, state)
        save_json(output / '.comic-sorting-state.json', state)
        clear_work_folders(exported, output, include_result=True)
        for selection, answer, expected in (
                ([fresh, exported], False, [(fresh, 'translate')]),
                ([fresh, exported], True, [(fresh, 'translate'), (exported, 'translate')]),
                ([fresh, exported], None, []),
                ([exported], AssertionError, [(exported, 'translate')])):
            with self.subTest(selection=selection, answer=answer), \
                    mock.patch.object(self.app, 'source_is_current', return_value=True), \
                    mock.patch.object(self.app, 'selected_chapters', return_value=selection), \
                    mock.patch('translation_queue.messagebox.askyesnocancel', side_effect=[answer]) as ask:
                q.jobs.clear()
                q.add_selected()
                self.assertEqual([(job.path, job.action) for job in q.jobs], expected)
                self.assertEqual(ask.call_count, int(len(selection) > 1))
                if ask.called:
                    self.assertEqual(ask.call_args.kwargs['default'], 'no')

    def test_added_chapters_translate_only_when_not_translated_or_exported(self):
        from comic_core import export_chapter, save_json, clear_work_folders
        from queue_worker import action_for
        q = self.app.translation_queue
        output = self.folder / 'Komga'
        self.app.komga_path.set(str(output))
        fresh, translated, exported = (self.chapter(name) for name in ('Chapter 1', 'Chapter 2', 'Chapter 3'))
        for path in (fresh, translated, exported):
            (path / '1.png').write_bytes(b'source')
        (fresh / 'result/1.png').unlink()
        state = {}
        export_chapter(exported.parent, exported, output, state)
        save_json(output / '.comic-sorting-state.json', state)
        clear_work_folders(exported, output, include_result=True)  # exported, then result cleared
        self.assertEqual([action_for(p, str(output)) for p in (fresh, translated, exported)],
                         ['translate', 'export', 'export'])
        self.assertEqual(action_for(exported, ''), 'translate')  # no Komga record to prove the export
        self.assertEqual(action_for(exported, str(output), picked=True), 'translate')
        self.assertEqual(action_for(translated, str(output), picked=True), 'export')
        with mock.patch('queue_worker.load_export_state') as reread:  # The export record is read once per call.
            q.add_paths([fresh, translated, exported])
            q.add_paths([fresh, translated])  # Already queued: the same jobs, not new ones.
        reread.assert_not_called()
        self.assertEqual([job.action for job in q.jobs], ['translate', 'export', 'export'])
        q.jobs.clear()
        q.add_paths([fresh, translated, exported], picked=[exported])  # picked alone: translate it again
        self.assertEqual([job.action for job in q.jobs], ['translate', 'export', 'translate'])
        q.jobs.clear()
        q.add_paths([fresh, translated, exported])
        q.running = True
        q.add_paths([fresh], 'translate')
        q.running = False
        self.assertEqual(len(q.jobs), 3)

    def test_enqueue_reveals_jobs_without_changing_selection_or_start_scope(self):
        q = self.app.translation_queue
        paths = [self.chapter(f'Chapter {i}') for i in range(1, 5)]
        q.add_paths(paths[:2])
        self.assertEqual(q.tree.selection(), ())
        self.assertEqual(q.start_targets(), tuple(q.jobs))
        first = str(id(q.jobs[0]))
        q.tree.selection_set(first)
        q.tree.focus(first)
        q.tree.item(q.tree.parent(first), open=False)
        q.add_paths([paths[2], paths[2]])
        added = str(id(q.jobs[-1]))
        self.assertEqual(q.label.get(), '已加入 1 項')
        self.assertEqual(q.tree.selection(), (first,))
        self.assertEqual(q.tree.focus(), first)
        self.assertEqual(q.start_targets(), (q.jobs[0],))
        parent = q.tree.parent(added)
        while parent:
            self.assertTrue(q.tree.item(parent, 'open'))
            parent = q.tree.parent(parent)
        q.search.set('Chapter 1')
        q.add_paths([paths[3]])
        self.assertEqual(q.search.get(), 'Chapter 1')
        self.assertFalse(q.tree.exists(str(id(q.jobs[-1]))))
        self.assertEqual(q.tree.selection(), (first,))
        self.assertEqual(q.start_targets(), (q.jobs[0],))
        self.assertEqual(len(q.jobs), 4)

    def test_search_shortcuts_stay_in_the_current_list_and_flush_filters(self):
        paths = [self.chapter(f'Chapter {i}') for i in (1, 2)]
        base = self.folder / 'Comics'
        self.app.apply_scan_data(base, self.app.scan_folder_data(base))
        q = self.app.translation_queue
        q.add_paths(paths)
        self.root.deiconify()
        self.root.update()
        for entry, variable, tree, owner in (
                (self.app.search_entry, self.app.search_text, self.app.folder_tree, self.app),
                (q.search_entry, q.search, q.tree, q)):
            with self.subTest(entry=str(entry)):
                variable.set('Chapter 2')
                scheduled = owner.search_after
                tree.focus_force()
                tree.event_generate('<Control-f>')
                self.root.update()
                self.assertEqual(self.root.focus_get(), entry)
                self.assertTrue(entry.selection_present())
                self.assertEqual(entry.index('sel.first'), 0)
                self.assertEqual(entry.index('sel.last'), len(variable.get()))
                entry.event_generate('<Return>')
                self.root.update()
                self.assertIsNone(owner.search_after)
                self.assertNotIn(scheduled, self.root.tk.call('after', 'info'))
                self.assertEqual(self.root.focus_get(), tree)
                if owner is q:
                    self.assertFalse(tree.exists(str(id(q.jobs[0]))))
                    self.assertTrue(tree.exists(str(id(q.jobs[1]))))
                else:
                    children = tree.get_children(tree.get_children()[0])
                    self.assertEqual([self.app.tree_items[item][1] for item in children], [paths[1]])
                entry.focus_force()
                entry.event_generate('<Escape>')
                self.root.update()
                self.assertEqual(variable.get(), '')
                self.assertIsNone(owner.search_after)
                self.assertEqual(self.root.focus_get(), tree)
        self.assertEqual(len(q.jobs), 2)

    def test_enqueue_adds_once_and_respects_busy_controls(self):
        paths = [self.chapter(f'Chapter {i}') for i in (1, 2, 3)]
        base = self.folder / 'Comics'
        self.app.base_path.set(str(base))
        self.app.apply_scan_data(base, self.app.scan_folder_data(base))
        self.app.folder_tree.selection_set(self.app.folder_tree.get_children()[0])
        self.app.on_tree_select()
        self.app.enqueue_button.invoke()
        self.assertEqual([job.path for job in self.app.translation_queue.jobs], paths)
        self.app.translation_queue.jobs.clear()
        self.app.manga_busy = True
        self.app.translation_queue.update_controls()
        self.assertTrue(self.app.enqueue_button.instate(['disabled']))
        self.app.translation_queue.add_selected()
        self.assertEqual(self.app.translation_queue.jobs, [])
        self.app.manga_busy = False


    def test_queue_search_batches_typing_and_flushes_before_selection_actions(self):
        q = self.app.translation_queue
        q.jobs = [Job(self.folder / 'Series' / name, 'export') for name in ('Chapter 1', 'Chapter 2')]
        q.render()
        self.root.update()
        with mock.patch.object(q, 'render', wraps=q.render) as render:
            for term in ('C', 'Ch', 'Chap', 'Chapter 1'):
                q.search.set(term)
            render.assert_not_called()
            self.assertIsNotNone(q.search_after)
            wait_until(self.root, lambda: q.search_after is None, 1, 'q.search_after is None')
            self.assertEqual(render.call_count, 1)
        q.tree.selection_set(str(id(q.jobs[0])))
        q.search.set('Chapter 2')
        q.remove()  # Flush the filter before using the old, now-hidden selection.
        self.assertEqual(len(q.jobs), 2)
        self.assertFalse(q.tree.exists(str(id(q.jobs[0]))))
        self.assertIsNone(q.search_after)

    def test_queue_search_filters_names_paths_and_keeps_hidden_jobs_running(self):
        q = self.app.translation_queue
        first = Job(self.folder / 'Comics' / 'Hero 漫畫' / 'Chapter 1', 'cleanup')
        second = Job(first.path.parent / 'Chapter 2', 'cleanup', 'failed', 'error')
        other = Job(self.folder / 'Comics' / 'Other' / 'Chapter 3', 'cleanup')
        q.jobs = [first, second, other]
        q.render()
        q.search.set('hERO 漫畫')
        q.apply_queue_filter()
        self.assertTrue(q.tree.exists(str(id(first))))
        self.assertTrue(q.tree.exists(str(id(second))))
        self.assertFalse(q.tree.exists(str(id(other))))
        self.assertEqual(q.search_count.get(), '顯示 2 / 3 項')
        series = 'series:' + str(first.path.parent)
        self.assertTrue(q.tree.item(series, 'open'))
        q.tree.selection_set(series)
        self.assertEqual(q.start_targets(), (first,))
        q.search.set(str(first.path).replace('\\', '/').upper())
        q.apply_queue_filter()
        self.assertEqual(q.search_count.get(), '顯示 1 / 3 項')
        q.active_jobs = (other,)
        q.events.put(('status', 0, 'running', ''))
        q.poll()
        self.assertEqual(other.status, 'running')
        self.assertFalse(q.tree.exists(str(id(other))))
        q.search.set('missing manga')
        q.apply_queue_filter()
        self.assertEqual(q.tree.get_children(), ())
        self.assertEqual(q.search_count.get(), '顯示 0 / 3 項')
        self.assertEqual(q.start_targets(), (first,))  # Search filters display, not the full queue.
        q.retry()  # No selection retries all failures, even hidden ones.
        self.assertEqual(q.search.get(), '')
        self.assertEqual(second.status, 'pending')
        self.assertEqual(q.tree.selection(), (str(id(second)),))
        self.assertEqual(q.jobs, [first, second, other])
        q.search.set('  chapter 1  ')
        q.apply_queue_filter()
        self.assertEqual(q.search_count.get(), '顯示 1 / 3 項')
        q.search.set('')
        q.apply_queue_filter()
        self.assertEqual(q.search_count.get(), '')  # Counts show only while searching.
        self.assertEqual(q.tree.set(str(id(other)), 'status'), '執行中')

    def test_selected_translation_range_and_manga_priority(self):
        q = self.app.translation_queue
        a = self.folder / 'A'
        b = self.folder / 'B'
        jobs = [Job(a / 'Chapter 1', 'translate'), Job(b / 'Chapter 1', 'translate'),
                Job(a / 'Chapter 2', 'translate'), Job(a / 'Chapter 1-10', 'translate'),
                Job(a / 'Chapter 3', 'translate', 'done'), Job(a / 'Chapter 1', 'cleanup')]
        q.jobs = jobs
        q.render()
        with mock.patch('translation_queue.QueueStartDialog') as dialog:
            q.tree.selection_set('series:' + str(a))
            targets = q.start_targets()
            dialog.return_value.result = [jobs[2].path]
            self.assertEqual(q.configure_start(targets), (jobs[2], jobs[3]))
            self.assertEqual(dialog.call_args.args[1], [jobs[0].path, jobs[2].path])
            dialog.return_value.result = None
            self.assertEqual(q.configure_start(targets), ())
            with mock.patch('translation_queue.threading.Thread') as worker:
                q.start(configure=True)
                worker.assert_not_called()
                self.assertFalse(q.running)
                self.assertIsNone(q.history_run)
            q.tree.selection_set(str(id(jobs[0])))
            dialog.reset_mock()
            self.assertEqual(q.configure_start(q.start_targets()), (jobs[0],))
            dialog.assert_not_called()
            q.tree.selection_set(('series:' + str(a), 'series:' + str(b)))
            targets = q.start_targets()
            dialog.return_value.result = [a, b]
            self.assertEqual(q.configure_start(targets), targets)  # Preserve even interleaved defaults.
            dialog.return_value.result = [b, a]
            self.assertEqual(q.configure_start(targets), (jobs[1], jobs[0], jobs[2], jobs[3], jobs[5]))
            self.assertTrue(dialog.call_args.kwargs['reorder'])
            with mock.patch.object(q, 'validate', return_value=True), \
                    mock.patch.object(q, 'confirm_cleanup', return_value=True), \
                    mock.patch('translation_queue.threading.Thread') as worker:
                q.start(configure=True)
                self.assertEqual(worker.call_args.kwargs['args'][0], (jobs[1], jobs[0], jobs[2], jobs[3], jobs[5]))
                self.assertEqual(q.history_run['jobs'][0]['path'], str(jobs[1].path))
            q.running = self.app.manga_busy = False
            q.tree.selection_remove(q.tree.selection())
            dialog.reset_mock()
            self.assertEqual(q.configure_start(q.start_targets()), targets)
            dialog.assert_not_called()
            q.jobs = [jobs[0], jobs[3]]  # One single chapter plus a merged chapter needs no question.
            q.render()
            q.tree.selection_set('series:' + str(a))
            self.assertEqual(q.configure_start(q.start_targets()), tuple(q.jobs))
            dialog.assert_not_called()

    def test_start_runs_selected_manga_without_extra_range_dialog(self):
        q = self.app.translation_queue
        q.add_paths([self.chapter('Chapter 1'), self.chapter('Chapter 2')], 'translate')
        q.tree.selection_set('series:' + str(q.jobs[0].path.parent))
        q.update_controls()
        with mock.patch.object(q, 'command'), mock.patch.object(q, 'confirm_cleanup', return_value=True), \
                mock.patch('translation_queue.QueueStartDialog') as dialog, \
                mock.patch('translation_queue.threading.Thread') as worker:
            q.start_button.invoke()
            dialog.assert_not_called()
            self.assertEqual(worker.call_args.kwargs['args'][0], tuple(q.jobs))
        q.running = self.app.manga_busy = False

    def test_cleanup_requires_export_and_direct_windows_reopen(self):
        q = self.app.translation_queue
        q.export.set(True)
        q.cleanup.set(True)
        q.step_buttons['export'].invoke()  # Turning off export also turns off automatic cleanup.
        self.assertFalse(q.cleanup.get())
        q.jobs = [Job(self.chapter('Chapter 1'), 'cleanup')]
        self.app.komga_path.set('')
        with mock.patch('translation_queue.messagebox.showerror') as error:
            self.assertFalse(q.validate())
        self.assertIn('Komga', error.call_args.args[1])
        q.history_button.invoke()
        window = q.history_window
        window.withdraw()
        q.history_button.invoke()
        self.root.update_idletasks()
        self.assertIs(q.history_window, window)
        self.assertEqual(window.state(), 'normal')
        window.destroy()

    def test_start_dialog_range_validation_drag_and_cancel(self):
        from queue_start_dialog import QueueStartDialog
        from types import SimpleNamespace
        paths = [self.folder / name for name in ('A', 'B', 'C')]
        with mock.patch.object(QueueStartDialog, 'wait_window'):
            dialog = QueueStartDialog(self.root, paths)
        self.assertEqual((dialog.first.get(), dialog.last.get()), ('1', '3'))
        dialog.first.set('3')
        dialog.last.set('1')
        with mock.patch('queue_start_dialog.messagebox.showerror'):
            self.assertFalse(dialog.validate())
        dialog.first.set('2')
        dialog.last.set('3')
        self.assertTrue(dialog.validate())
        dialog.apply()
        self.assertEqual(dialog.result, paths[1:])
        dialog.destroy()
        with mock.patch.object(QueueStartDialog, 'wait_window'):
            dialog = QueueStartDialog(self.root, paths, reorder=True)
        dialog.update_idletasks()
        first_y = dialog.list.bbox('0')[1] + 3
        last_y = dialog.list.bbox('2')[1] + 3
        dialog.begin_drag(SimpleNamespace(y=first_y))
        dialog.drag(SimpleNamespace(y=last_y))
        dialog.apply()
        self.assertEqual(dialog.result, [paths[1], paths[2], paths[0]])
        dialog.destroy()
        with mock.patch.object(QueueStartDialog, 'wait_window'):
            dialog = QueueStartDialog(self.root, paths, reorder=True)
        dialog.cancel()
        self.assertIsNone(dialog.result)

    def test_start_uses_selected_scope_and_clear_restores_full_order(self):
        q = self.app.translation_queue
        self.app.komga_path.set(str(self.folder / 'Komga'))
        paths = [self.chapter(f'Chapter {i}') for i in range(3)]
        jobs = [Job(paths[0], 'cleanup'), Job(paths[1], 'cleanup'),
                Job(paths[2], 'cleanup', 'done'),
                Job(self.folder / 'Elsewhere' / 'Other' / 'Chapter 1', 'translate', 'failed'),
                Job(self.folder / 'Elsewhere' / 'Other' / 'Chapter 1', 'translate')]
        q.jobs = jobs
        q.cleanup.set(False)
        q.render()
        q.tree.selection_set(str(id(jobs[0])))
        q.update_controls()
        self.assertEqual(q.start_button['text'], '執行選取（1 項）')
        self.assertEqual(q.start_targets(), (jobs[0],))
        q.tree.selection_set('series:' + str(paths[0].parent))
        self.assertEqual(q.start_targets(), tuple(jobs[:2]))
        q.tree.selection_set('path:' + str(paths[0].parent.parent))
        self.assertEqual(q.start_targets(), tuple(jobs[:2]))
        with mock.patch('translation_queue.threading.Thread') as worker, \
                mock.patch.object(q, 'command', side_effect=AssertionError('unselected translator must not validate')), \
                mock.patch('translation_queue.messagebox.askyesno', return_value=True):
            q.context_menu.invoke(q.run_menu_index)
            self.assertEqual(worker.call_args.kwargs['args'][0], tuple(jobs[:2]))
            self.assertEqual(worker.call_args.kwargs['kwargs']['blocked_jobs'], set())
            self.assertEqual(len(q.history_run['jobs']), 2)
            self.assertEqual(jobs[4].status, 'pending')
            q.tree.selection_set(str(id(jobs[4])))
            q.pause_requested.set()
            q.start()
            self.assertEqual(worker.call_count, 1)
            self.assertEqual(q.active_jobs, tuple(jobs[:2]))
        q.running = self.app.manga_busy = False
        q.tree.selection_set(str(id(jobs[2])))
        q.update_controls()
        self.assertTrue(q.start_button.instate(['disabled']))
        q.run_action('取消選取')
        self.assertEqual(q.tree.selection(), ())
        self.assertEqual(q.start_button['text'], '開始執行')
        self.assertEqual(q.start_targets(), (jobs[0], jobs[1], jobs[4]))

    def test_details_boxes_hide_while_empty(self):
        for variable, label in ((self.app.folder_details, self.app.folder_details_label),
                                (self.app.translation_queue.selection_details, self.app.translation_queue.selection_label)):
            variable.set('')
            self.assertEqual(label.master.winfo_manager(), '')
            variable.set('detail')
            self.assertEqual(label.master.winfo_manager(), 'grid')
            self.assertEqual(label.master.grid_info()['row'], 2)
            variable.set('')
            self.assertEqual(label.master.winfo_manager(), '')

    def test_render_restores_selection_with_one_select_event(self):
        q = self.app.translation_queue
        q.jobs = [Job(self.chapter(f'Chapter {number}'), 'translate', 'pending') for number in range(1, 6)]
        q.render()
        ids = [str(id(job)) for job in q.jobs]
        q.tree.selection_set(ids)
        self.root.update()
        with mock.patch.object(q, 'update_controls') as update:
            q.render()
            self.root.update()
        self.assertEqual(set(q.tree.selection()), set(ids))
        self.assertLessEqual(update.call_count, 2)

    def test_queue_actions_follow_selection_and_running_state(self):
        q = self.app.translation_queue
        q.jobs = [Job(self.chapter('Chapter 1'), 'translate', 'failed', 'error'),
                  Job(self.chapter('Chapter 2'), 'translate', 'done')]
        q.render()
        q.update_controls()
        self.assertEqual(q.action_states['移除選取'], 'disabled')
        self.assertEqual(q.action_states['重試'], 'normal')
        q.tree.selection_set(str(id(q.jobs[0])))
        q.update_controls()
        self.assertEqual(q.action_states['上移'], 'disabled')
        self.assertEqual(q.action_states['下移'], 'normal')
        q.sync_menu(q.context_menu)
        q.sync_menu(q.operations_menu)
        self.assertEqual(q.context_menu.entrycget(2, 'state'), 'disabled')
        self.assertEqual(q.context_menu.entrycget(3, 'state'), 'normal')
        # Row commands are only in the right-click menu; Esc deselects, so no menu offers it.
        labels = [q.operations_menu.entrycget(i, 'label') for i in range(q.operations_menu.index('end') + 1)]
        self.assertEqual(labels, ['加入指定路徑…', '清除已完成'])
        self.assertEqual([q.operations_menu.entrycget(i, 'state') for i in (0, 1)], ['normal', 'normal'])
        context = [q.context_menu.entrycget(i, 'label') for i in range(q.context_menu.index('end') + 1)
                   if q.context_menu.type(i) != 'separator']
        self.assertNotIn('取消選取', context)
        self.assertTrue({'重試', '上移', '下移', '移到最上', '移到最下', '重新翻譯', '強制重新匯出'} <= set(context))
        self.assertEqual(q.action_states['重試'], 'normal')
        before = [(id(job), job.status, job.error) for job in q.jobs]
        q.running = True
        try:
            q.update_controls()
            self.assertTrue(all(state == 'disabled' for label, state in q.action_states.items() if label != '取消選取'))
            q.add_paths([q.jobs[0].path])
            q.add_paths([self.folder / 'extra'])
            q.retry()
            q.move(1)
            q.clear_completed()
            self.assertEqual([(id(job), job.status, job.error) for job in q.jobs], before)
            q.pause_requested.set()
            q.update_controls()
            self.assertEqual(q.start_button['text'], '繼續佇列')
        finally:
            q.running = False
            q.pause_requested.clear()

    def test_table_shortcuts_select_copy_and_clear_without_editing_queue(self):
        from ui_interactions import bind_table_shortcuts
        q = self.app.translation_queue
        q.jobs = [Job(self.chapter('Chapter 1'), 'translate'), Job(self.chapter('Chapter 2'), 'translate')]
        q.render()
        # Invoke the registered Tcl callbacks so this also works with a withdrawn test window.
        bind_table_shortcuts(q.tree, q.selected_paths)
        for event in ('<Control-a>', '<Control-c>'):
            command = q.tree.bind(event).split('[', 1)[1].split()[0]
            self.root.tk.call(command)
        self.assertEqual(self.root.clipboard_get().splitlines(), [str(j.path) for j in q.jobs])
        self.assertEqual(len(q.selected_job_ids()), 2)
        command = q.tree.bind('<Escape>').split('[', 1)[1].split()[0]
        self.root.tk.call(command)
        self.assertEqual(q.tree.selection(), ())
        self.assertEqual(len(q.jobs), 2)

    def test_manga_columns_fit_and_selection_shows_complete_details(self):
        from types import SimpleNamespace
        chapter = self.chapter("Chapter 1-50")
        base = self.folder / "Comics"
        self.app.apply_scan_data(base, self.app.scan_folder_data(base))
        tree = self.app.folder_tree
        for width in (760, 1200, 1600):
            self.app.fit_folder_columns(SimpleNamespace(width=width))
            self.assertLessEqual(sum(tree.column(c, "width") for c in ("#0", *tree["displaycolumns"])), width)
        parent = tree.get_children()[0]
        leaf = tree.get_children(parent)[0]
        tree.selection_set(leaf)
        self.app.on_tree_select()
        preview = "\n".join(self.app.folder_details.get().splitlines()[:2])
        self.assertNotIn(str(chapter), preview)
        self.assertNotIn(tree.set(leaf, 'updated'), preview)
        self.assertIn(str(chapter), self.app.folder_details.get())
        self.assertIn(tree.set(leaf, 'updated'), self.app.folder_details.get())
        self.assertIn(tree.set(leaf, 'status'), self.app.folder_details.get())
        self.assertEqual(self.app.scan_status_text.get(), '1 部漫畫 · 1 個資料夾')
        tree.selection_set(parent)
        self.app.on_tree_select()
        self.assertIn('1 個資料夾', self.app.folder_details.get().splitlines()[1])

    def test_compact_summary_preserves_full_totals_and_unknown_counts(self):
        q = self.app.translation_queue
        q.jobs = [Job(self.chapter(f'Chapter {i}'), 'translate', status=status)
                  for i, status in enumerate(('pending', 'prepared', 'done', 'blocked'), 1)]
        pending = q.jobs[:2]
        for job in pending:
            q.pending_file_counts[str(id(job))] = None
            q.count_cache[job.path] = None
        q.update_summary()
        self.assertEqual(q.summary_preview.get().splitlines()[0], '佇列 4 項 · 待執行 2 · 完成 1 · 需處理 1')
        self.assertIn('頁數尚未確認', q.summary_preview.get())
        self.assertNotIn('待翻譯 0 頁', q.summary_preview.get())
        self.assertIn('頁數尚未確認', q.summary.get())
        self.assertNotIn('待翻譯 0 頁', q.summary.get())
        self.assertIn('尚未確認', q.selection_page_count(pending))
        for job in pending:
            q.pending_file_counts[str(id(job))] = 0
            q.count_cache[job.path] = 0
        q.update_summary()
        self.assertIn('待翻譯 0 頁', q.summary_preview.get())
        self.assertEqual(q.selection_page_count(pending), '0 頁')
        for job, count in zip(pending, (3, 4)):
            q.pending_file_counts[str(id(job))] = count
            q.count_cache[job.path] = count
        q.update_summary()
        self.assertIn('待翻譯 7 頁', q.summary_preview.get())
        self.assertNotIn('｜', q.summary_preview.get())
        for job in pending:
            job.status = 'done'
        q.update_summary()
        self.assertEqual(q.summary_preview.get(), '佇列 4 項 · 待執行 0 · 完成 3 · 需處理 1')
        q.jobs[-1].status = 'done'
        q.update_summary()
        self.assertEqual(q.summary_preview.get(), '佇列 4 項 · 待執行 0 · 完成 4')


    def test_queue_columns_fit_window_and_selected_details_keep_full_path(self):
        from types import SimpleNamespace
        q = self.app.translation_queue
        path = self.folder / ("Long 漫畫 name " * 12) / "Chapter 1-100"
        q.jobs = [Job(path, "translate", status="failed", error="Selected model is at capacity")]
        q.render()
        item = str(id(q.jobs[0]))
        q.tree.selection_set(item)
        q.update_controls()
        for width in (340, 520, 760, 1200, 1600):
            q.fit_columns(SimpleNamespace(width=width))
            self.assertIn("status", q.tree["displaycolumns"])
            self.assertLessEqual(sum(q.tree.column(c, "width") for c in ("#0", *q.tree["displaycolumns"])), width)
            self.assertTrue(all(q.tree.column(c, "width") >= 40 for c in q.tree["displaycolumns"]))
        self.assertIn("error_reason", q.tree["displaycolumns"])
        self.assertTrue(q.selection_details.get().splitlines()[0].startswith(path.name))
        self.assertIn("滿載", q.selection_details.get().splitlines()[1])
        self.assertIn(str(path), q.selection_details.get())
        self.assertIn('滿載', q.selection_details.get())
        self.assertNotIn('LLM_CAPACITY', q.selection_details.get())
        q.tree.selection_set(q.tree.parent(item))
        q.update_controls()
        self.assertEqual(q.selection_details.get().splitlines()[0], path.parent.name)
        self.assertIn(str(path.parent), q.selection_details.get())
        self.assertIn('共 1 項，含 1 個整合章節：失敗 1', q.selection_details.get())
        self.assertIn('頁數：', q.selection_details.get())

    def test_queue_groups_paths_series_and_chapters_without_reordering_jobs(self):
        q = self.app.translation_queue
        base = self.folder / "Comics"
        paths = [base / "漫畫 A" / "Chapter 1-10", base / "漫畫 B" / "Chapter 1-5", base / "漫畫 A" / "Chapter 11-20"]
        q.jobs = [Job(path, "translate") for path in paths]
        q.render()
        root = q.tree.get_children()[0]
        series = q.tree.get_children(root)
        self.assertEqual(q.tree.item(root, "text"), base.name)
        self.assertEqual([q.tree.item(item, "text") for item in series], ["漫畫 A", "漫畫 B"])
        self.assertEqual([q.tree.item(item, "text") for item in q.tree.get_children(series[0])], ["1. Chapter 1-10", "3. Chapter 11-20"])
        self.assertTrue(q.tree.item(root, "open"))
        self.assertFalse(q.tree.item(series[0], "open"))
        self.assertEqual([job.path for job in q.jobs], paths)
        q.tree.item(root, open=False)
        q.render()
        self.assertFalse(q.tree.item(root, "open"))
        q.tree.item(root, open=True)
        q.tree.item(series[0], open=True)
        q.tree.selection_set(series[0])
        q.render()
        self.assertTrue(q.tree.item(series[0], "open"))
        self.assertEqual(q.selected_job_ids(), {str(id(q.jobs[0])), str(id(q.jobs[2]))})
        q.remove()
        self.assertEqual([job.path for job in q.jobs], [paths[1]])
        q.tree.delete(*q.tree.get_children())
        q.jobs.append(Job(self.folder / "Other" / "漫畫 C" / "Chapter 1", "translate"))
        q.render()
        roots = q.tree.get_children()
        self.assertEqual(len(roots), 2)
        self.assertTrue(all(not q.tree.item(item, "open") for item in roots))

    def test_export_all_manga_names_ignores_filter_and_handles_cancel_and_errors(self):
        base = self.folder / "Comics"
        for name in ("日本語 漫畫", "Series 10", "Series 2"):
            for chapter in ("Chapter 1", "Chapter 2"):
                folder = base / name / chapter / "result"
                folder.mkdir(parents=True)
                (folder / "1.png").write_bytes(b"image")
        self.app.apply_scan_data(base, self.app.scan_folder_data(base))
        self.app.sort_by_column("name")
        self.app.search_text.set("Series 2")
        self.root.after_cancel(self.app.search_after)
        self.app.apply_filter()
        output = self.folder / "names.txt"
        with mock.patch.object(comic.filedialog, "asksaveasfilename", return_value=str(output)), mock.patch.object(comic.messagebox, "showinfo"):
            self.app.export_manga_names()
        self.assertEqual(output.read_text(encoding="utf-8-sig").splitlines(), ["Series 2", "Series 10", "日本語 漫畫"])
        with mock.patch.object(comic.filedialog, "asksaveasfilename", return_value=""), mock.patch.object(Path, "write_text") as write:
            self.app.export_manga_names()
            write.assert_not_called()
        with mock.patch.object(comic.filedialog, "asksaveasfilename", return_value=str(output)), mock.patch.object(Path, "write_text", side_effect=PermissionError("locked")), mock.patch.object(comic.messagebox, "showerror") as error:
            self.app.export_manga_names()
            error.assert_called_once()

    def test_clearing_search_restores_expansion_from_before_the_search(self):
        base = self.folder / "Comics"
        for name in ("Alpha", "Beta"):
            folder = base / name / "Chapter 1" / "result"
            folder.mkdir(parents=True)
            (folder / "1.png").write_bytes(b"image")
        app, tree = self.app, self.app.folder_tree
        app.apply_scan_data(base, app.scan_folder_data(base))
        opened = {app.tree_items[item][1]: item for item in tree.get_children()}[base / "Alpha"]
        tree.item(opened, open=True)
        for query in ("Chapter", ""):
            app.search_text.set(query)
            app.apply_filter()
        self.assertEqual({app.tree_items[item][1] for item in tree.get_children() if tree.item(item, "open")},
                         {base / "Alpha"})

    def test_multi_selection_filter_and_rescan_preserve_scope(self):
        first, second = self.chapter("Chapter 1"), self.chapter("Chapter 2")
        base = self.folder / "Comics"
        self.app.apply_scan_data(base, self.app.scan_folder_data(base))
        parent = self.app.folder_tree.get_children()[0]
        children = self.app.folder_tree.get_children(parent)
        self.app.folder_tree.selection_set(parent, *children)
        self.assertEqual(self.app.selected_chapters(), [first, second])
        self.app.folder_tree.selection_set(children[1])
        self.app.folder_tree.item(parent, open=True)
        self.app.apply_scan_data(base, self.app.scan_folder_data(base))
        self.assertEqual(self.app.selected_chapters(), [second])
        parent = self.app.folder_tree.get_children()[0]
        self.assertTrue(self.app.folder_tree.item(parent, "open"))
        self.app.search_text.set("Chapter 1")
        wait_until(self.root, lambda: self.app.search_after is None, 1, 'self.app.search_after is None')
        parent = self.app.folder_tree.get_children()[0]
        self.app.folder_tree.selection_set(parent)
        self.assertEqual(self.app.selected_chapters(), [first])

    def test_parent_menu_selects_all_chapters_including_filtered_then_enqueues(self):
        chapters = [self.chapter(f'Chapter {n}') for n in (1, 2, 10)]
        base = self.folder / 'Comics'
        other = base / 'Other' / 'Chapter 1'
        other.mkdir(parents=True)
        (other / '1.png').write_bytes(b'image')
        self.app.apply_scan_data(base, self.app.scan_folder_data(base))
        tree, q, menu = self.app.folder_tree, self.app.translation_queue, self.app.folder_context_menu
        self.root.deiconify()
        self.root.update()

        def right_click(path):
            item = next(key for key, (_, value) in self.app.tree_items.items() if value == path)
            tree.see(item)
            self.root.update()
            x, y, _, height = tree.bbox(item)
            with mock.patch.object(menu, 'tk_popup') as popup:
                tree.event_generate('<Button-3>', x=x + 50, y=y + height // 2)
                popup.assert_called_once()
            return item

        parent = right_click(chapters[0].parent)
        self.assertFalse(tree.item(parent, 'open'))
        menu.invoke(1)
        self.assertTrue(tree.item(parent, 'open'))
        self.assertEqual(tree.selection(), tree.get_children(parent))
        self.assertEqual(self.app.selected_chapters(), chapters)
        self.assertEqual(self.app.selection_text.get(), '已選取 3 個資料夾')
        tree.selection_remove(tree.get_children(parent)[1])
        self.assertEqual(self.app.selected_chapters(), [chapters[0], chapters[2]])

        self.app.search_text.set('Chapter 2')
        self.root.after_cancel(self.app.search_after)
        self.app.apply_filter()
        parent = right_click(chapters[0].parent)
        self.assertEqual(len(tree.get_children(parent)), 1)
        self.assertIn('清除搜尋', menu.entrycget(1, 'label'))
        menu.invoke(1)
        self.assertEqual(self.app.search_text.get(), '')
        self.assertIsNone(self.app.search_after)
        self.assertEqual(self.app.selected_chapters(), chapters)
        self.assertEqual(len(tree.selection()), 3)
        self.assertTrue(all(self.app.tree_items[item][0] == 'chapter' for item in tree.selection()))
        with mock.patch.object(q, 'start') as start:
            q.add_selected()
            q.add_selected()
            start.assert_not_called()
        self.assertEqual([job.path for job in q.jobs], chapters)
        self.assertTrue(all(job.status == 'pending' for job in q.jobs))
        right_click(chapters[0])
        self.assertEqual(menu.entrycget(1, 'state'), 'disabled')
        for running, busy in ((True, False), (False, True)):
            q.running, self.app.manga_busy = running, busy
            parent = right_click(chapters[0].parent)
            self.assertEqual(menu.entrycget(1, 'state'), 'disabled')
            self.app.select_all_chapters(chapters[0].parent, base)
            self.assertEqual(tree.selection(), (parent,))
        q.running = self.app.manga_busy = False
        self.app.apply_scan_data(chapters[0].parent, self.app.scan_folder_data(chapters[0].parent))
        right_click(chapters[0].parent)
        self.assertEqual(menu.entrycget(0, 'state'), 'disabled')  # Root cannot be deleted, but can select chapters.
        menu.invoke(1)
        self.assertEqual(self.app.selected_chapters(), chapters)

    def test_queue_persists_orders_retries_and_skips_completed(self):
        first, second = self.chapter("Chapter 1"), self.chapter("Chapter 2")
        q = self.app.translation_queue
        q.add_paths([first, second], "export")
        q.tree.selection_set(str(id(q.jobs[1])))
        q.move(-1)
        self.assertEqual([j.path for j in q.jobs], [second, first])
        q.jobs[0].status = "failed"
        q.jobs[0].error = "problem"
        q.retry()
        self.assertEqual((q.jobs[0].status, q.jobs[0].error), ("pending", ""))
        q.jobs[0].status = "done"
        self.app.komga_path.set(str(self.folder / "Komga"))
        q.clear_selection()
        q.start()
        wait_until(self.root, lambda: not q.running, 5, 'not q.running')
        self.assertTrue((self.folder / "Komga/Series/Chapter 1.cbz").is_file())
        self.assertFalse((self.folder / "Komga/Series/Chapter 2.cbz").exists())
        self.assertEqual([j.status for j in q.jobs], ["done", "done"])
        with mock.patch("translation_queue.threading.Thread") as thread:
            q.start()
            thread.assert_not_called()
        self.root.destroy()
        self.root = self.new_window()
        self.root.withdraw()
        self.app = comic.FileAggregatorApp(self.root)
        restored = self.app.translation_queue
        self.assertEqual([(j.path, j.status) for j in restored.jobs], [(second, "done"), (first, "done")])
        restored.clear_completed()
        self.assertEqual(restored.jobs, [])

    def test_folder_types_stay_distinct_in_scan_selection_and_queue(self):
        first, last, merged = [self.chapter(name) for name in ('Chapter 1', 'Chapter 45', 'Chapter 1-45')]
        base = self.folder / 'Comics'
        self.app.apply_scan_data(base, self.app.scan_folder_data(base))
        tree, q = self.app.folder_tree, self.app.translation_queue
        tree.get_children(tree.get_children()[0])
        items = {path: item for item, (_, path) in self.app.tree_items.items()}
        self.assertEqual(tree.set(items[first], 'kind'), '單一章節')
        self.assertEqual(tree.set(items[merged], 'kind'), '整合資料夾')
        self.assertEqual(self.app.tree_items[items[merged]][0], 'merged')
        self.assertIn('2 單一', tree.set(items[first.parent], 'status'))
        self.assertIn('1 整合', tree.set(items[first.parent], 'status'))
        self.app.select_all_chapters(first.parent, base, 'chapter')
        self.assertEqual(self.app.selected_chapters(), [first, last])
        q.add_selected()
        self.app.search_text.set('Chapter 45')
        self.root.after_cancel(self.app.search_after)
        self.app.apply_filter()
        self.app.select_all_chapters(first.parent, base, 'merged')
        self.assertEqual(self.app.selected_chapters(), [merged])
        self.assertEqual(self.app.search_text.get(), '')
        q.add_selected()
        self.assertEqual([q.tree.set(str(id(job)), 'kind') for job in q.jobs],
                         ['單一章節', '單一章節', '整合資料夾'])
        # Rescan and double-click retain the merged leaf's existing queue behavior.
        self.app.select_all_chapters(first.parent, base, 'merged')
        self.app.apply_scan_data(base, self.app.scan_folder_data(base))
        self.assertEqual(self.app.selected_chapters(), [merged])
        self.root.deiconify()
        item = next(key for key, (_, path) in self.app.tree_items.items() if path == merged)
        tree.see(item)
        self.root.update()
        x, y, _, height = tree.bbox(item)
        self.double_click(x + 80, y + height // 2, 50000)
        self.assertEqual(len(q.jobs), 3)
        self.assertTrue(all(job.status == 'pending' for job in q.jobs))
        parent = tree.parent(item)
        tree.see(parent)
        self.root.update()
        x, y, _, height = tree.bbox(parent)
        with mock.patch.object(self.app.folder_context_menu, 'tk_popup'):
            tree.event_generate('<Button-3>', x=x + 50, y=y + height // 2)
        self.app.folder_context_menu.invoke(2)
        self.assertEqual(self.app.selected_chapters(), [first, last])
        self.app.folder_context_menu.invoke(3)
        self.assertEqual(self.app.selected_chapters(), [merged])

    def test_queue_error_columns_update_persist_show_details_and_clear_on_retry(self):
        first = self.chapter('Chapter 1')
        q = self.app.translation_queue
        q.add_paths([first], 'translate')
        with mock.patch.object(q, 'validate', return_value=True), mock.patch('translation_queue.threading.Thread'):
            q.start()
        original = 'Codex turn failed: Selected model is at capacity. Please try a different model.'
        q.events.put(('status', 0, 'failed', original))
        q.events.put(('done',))
        q.poll()
        item = str(id(q.jobs[0]))
        self.assertEqual(q.tree.set(item, 'status'), '失敗')
        self.assertNotIn('error_code', q.tree['columns'])
        self.assertIn('滿載', q.tree.set(item, 'error_reason'))
        q.tree.selection_set(item)
        detail = q.show_details()
        self.assertNotIn('LLM_CAPACITY', detail.content.get())
        self.assertIn('滿載', detail.content.get())
        self.assertIn(original, detail.content.get())
        detail.copy_button.invoke()
        self.assertEqual(self.root.clipboard_get(), detail.content.get())
        detail.destroy()
        q.update_selection_details()
        self.assertIn('滿載', q.selection_details.get().splitlines()[1])
        q.open_history()
        history = q.history_window
        batch = history.tree.get_children()[0]
        history.load_children(batch)
        folder = history.tree.get_children(batch)[0]
        self.assertIn('滿載', history.tree.set(folder, 'error_reason'))
        history.tree.selection_set(folder)
        history.show_details()
        with mock.patch.object(history.tree, 'identify_row', return_value=folder), \
                mock.patch.object(history.tree, 'identify_region', return_value='cell'), \
                mock.patch('queue_history.show_text') as detail:
            history.show_error(mock.Mock(x=1, y=1))
        self.assertIn(original, detail.call_args.args[2])
        self.assertNotIn(original, detail_values(history))
        self.assertNotIn('LLM_CAPACITY', detail_values(history))
        # Existing persisted raw errors remain sufficient after restart.
        saved = comic.load_json(self.settings, {})
        self.assertEqual(saved['bt_jobs'][0]['error'], original)
        restored_root = tk.Toplevel(self.root)
        try:
            restored = comic.FileAggregatorApp(restored_root).translation_queue
            item = str(id(restored.jobs[0]))
            self.assertIn('滿載', restored.tree.set(item, 'error_reason'))
            restored.tree.selection_set(item)
            restored.retry()
            self.assertNotIn('error_code', restored.tree['columns'])
            self.assertEqual(restored.tree.set(item, 'error_reason'), '')
        finally:
            restored_root.destroy()
        history.refresh()
        history.load_children(history.tree.get_children()[0])
        folder = history.tree.get_children(history.tree.get_children()[0])[0]
        self.assertIn('滿載', history.tree.set(folder, 'error_reason'))

    def test_ntfy_queue_events_report_results_and_deduplicate(self):
        q = self.app.translation_queue
        q.add_paths([self.chapter('Chapter 1'), self.chapter('Chapter 2')], 'translate')
        with mock.patch.object(q, 'validate', return_value=True), mock.patch('translation_queue.threading.Thread'):
            q.start()
        with mock.patch.object(q.notifications, 'send') as send:
            for index, status, error in ((0, 'failed', 'Selected model is at capacity'), (1, 'done', '')):
                q.events.put(('status', index, status, error))
                q.events.put(('job_time', index, '2026-09-15T01:00:00+08:00', '2026-09-15T01:00:15+08:00', 15))
                q.events.put(('job_time', index, '2026-09-15T01:00:00+08:00', '2026-09-15T01:00:15+08:00', 15))
            q.events.put(('run_time', '2026-09-15T01:00:00+08:00', '2026-09-15T01:00:30+08:00', 30))
            q.events.put(('done',))
            q.poll()
            q.notify_run()
            self.assertEqual(send.call_count, 3)
            failure, success, total = [call.args for call in send.call_args_list]
            self.assertEqual((failure[0], success[0], total[0]), ('failed', 'success', 'done'))
            self.assertNotIn('LLM_CAPACITY', failure[2])
            # The chapter name moved into the title so a phone shows it without expanding.
            self.assertEqual(failure[1], '失敗：Series / Chapter 1')
            self.assertEqual(success[1], '完成：Series / Chapter 2')
            self.assertNotIn(str(self.folder), failure[1] + failure[2])
            self.assertIn('滿載', failure[2])
            self.assertIn('耗時 00:00:15', success[2])
            self.assertEqual((failure[4], success[4]), (('x',), ('white_check_mark',)))
            self.assertEqual(total[1], '佇列結束：完成 1 項，需查看')
            self.assertEqual(total[2].splitlines()[0], '完成 1｜失敗 1')  # Zero counts are left out.
            self.assertIn('耗時 00:00:30', total[2])
            self.assertIn('• Series / Chapter 1：', total[2])
            self.assertEqual(total[4], ('warning',))
            # A quota stop: no per-chapter notice, the summary title says when the queue continues.
            q.active_jobs[0].error = 'Codex turn failed: You have hit your usage limit'
            send.reset_mock()
            q.notified_jobs.discard(0)
            q.notify_job(0)
            q.notified_run = None
            q.notify_run('額度用完，已排程 09-15 06:00 自動續跑', True)
            (event, title, body, priority, tags), = [call.args for call in send.call_args_list]
            self.assertEqual((event, title, priority, tags), ('done', '額度用完，已排程 09-15 06:00 自動續跑', 3, ('hourglass',)))
            self.assertNotIn('Chapter 1', body)
            self.assertFalse(q.running)
            self.assertFalse(q.stop.is_set())

    def test_ntfy_settings_defaults_encrypted_token_and_restart(self):
        n = self.app.translation_queue.notifications
        self.assertFalse(n.enabled.get())
        self.assertTrue(n.done.get())
        self.assertTrue(n.failed.get())
        self.assertFalse(n.success.get())
        with mock.patch.object(n, 'enqueue') as enqueue:
            n.send('done', 'title', 'body')
            enqueue.assert_not_called()
        n.enabled.set(True)
        n.topic.set('comic-private')
        n.token.set('tk_' + 'z' * 40)
        n.success.set(True)
        self.assertTrue(n.save())
        saved = comic.load_json(self.settings, {})
        self.assertNotIn('tk_' + 'z' * 40, self.settings.read_text(encoding='utf-8'))
        self.assertTrue(saved['ntfy_token_protected'])
        restored_root = tk.Toplevel(self.root)
        try:
            restored = comic.FileAggregatorApp(restored_root).translation_queue.notifications
            self.assertTrue(restored.enabled.get())
            self.assertTrue(restored.success.get())
            self.assertEqual(restored.token.get(), 'tk_' + 'z' * 40)
            with mock.patch.object(restored, 'enqueue') as enqueue:
                restored.send('failed', 'title', 'body', 4)
                self.assertEqual(enqueue.call_args.args[0]['token'], 'tk_' + 'z' * 40)
            restored.token.set('')
            restored.enabled.set(False)
            self.assertTrue(restored.save())
            self.assertEqual(comic.load_json(self.settings, {})['ntfy_token_protected'], '')
        finally:
            restored_root.destroy()

    def test_ntfy_delivery_runs_in_background_and_failure_does_not_stop_queue(self):
        n = self.app.translation_queue.notifications
        entered, release = threading.Event(), threading.Event()

        def delayed_publish(*_args, **_kwargs):
            entered.set()
            release.wait(3)
            return 'NTFY_CLOUDFLARE_1010'

        with mock.patch('ntfy_notifications.publish', side_effect=delayed_publish):
            n.test()  # Explicit test works even while automatic notifications are off.
            self.assertTrue(entered.wait(2))
            self.assertEqual(str(n.test_button['state']), 'disabled')
            self.root.update()
            self.assertEqual(n.pending, 1)
            release.set()
            wait_until(self.root, lambda: not n.pending, 3, 'not n.pending')
            self.assertIn('NTFY_CLOUDFLARE_1010', n.status.get())
            self.assertIn('Cloudflare 阻擋用戶端', n.status.get())
            self.assertFalse(self.app.translation_queue.stop.is_set())
            self.assertEqual(str(n.test_button['state']), 'normal')

    def test_series_sort_settings_preserve_chapters_selection_and_survive_restart(self):
        base = self.folder / "Comics"
        for name, count in (("Series 2", 1), ("Series 10", 3), ("Other", 2)):
            for number in (2, 10, 11)[:count]:
                result = base / name / f"Chapter {number}" / "result"
                result.mkdir(parents=True)
                (result / "1.png").write_bytes(b"image")
        data = self.app.scan_folder_data(base)
        for path in data[2]:
            data[2][path], data[3][path] = {
                "Series 2": (200, 3000), "Series 10": (100, 30), "Other": (300, 200)
            }[path.parent.name]
        self.app.apply_scan_data(base, data)
        tree = self.app.folder_tree
        parent = next(item for item in tree.get_children() if self.app.tree_items[item][1].name == "Series 10")
        tree.item(parent, open=True)
        tree.selection_set(tree.get_children(parent)[1])
        self.root.update()
        selected = base / "Series 10/Chapter 10"

        def displayed_names():
            return [self.app.tree_items[item][1].name for item in self.app.folder_tree.get_children()]

        expected = {"updated": ["Series 10", "Series 2", "Other"],
                    "name": ["Other", "Series 2", "Series 10"],
                    "chapters": ["Series 2", "Other", "Series 10"],
                    "size": ["Series 10", "Other", "Series 2"]}
        self.assertEqual(displayed_names(), list(reversed(expected["updated"])))
        for key, names in expected.items():
            for descending in (False, True):
                with self.subTest(field=key, descending=descending):
                    column = {"name": "#0", "chapters": "status"}.get(key, key)
                    self.root.tk.call(tree.heading(column, "command"))
                    self.assertEqual(displayed_names(), list(reversed(names)) if descending else names)
                    self.assertEqual(self.app.selected_chapters(), [selected])
                    parent = tree.parent(tree.selection()[0])
                    self.assertTrue(tree.item(parent, "open"))
                    self.assertEqual([tree.item(item, 'text') for item in tree.get_children(parent)],
                                     ["1. Chapter 2", "2. Chapter 10", "3. Chapter 11"])
                    column = {"name": "#0", "chapters": "status"}.get(key, key)
                    self.assertTrue(tree.heading(column, 'text').endswith('↓' if descending else '↑'))
                    saved = comic.load_json(self.settings, {})
                    self.assertEqual((saved['series_sort'], saved['series_sort_descending']), (key, descending))

        with mock.patch.object(self.app, "save_settings", return_value=False):
            self.root.tk.call(tree.heading("#0", "command"))
        self.assertEqual(self.app.series_sort, "size")
        self.app.search_text.set("Series")
        self.root.after_cancel(self.app.search_after)
        self.app.apply_filter()
        self.assertEqual(displayed_names(), ["Series 2", "Series 10"])
        self.root.update_idletasks()
        self.root.destroy()
        self.root = self.new_window()
        self.root.withdraw()
        self.app = comic.FileAggregatorApp(self.root)
        self.app.apply_scan_data(base, data)
        self.assertEqual(displayed_names(), ["Series 2", "Other", "Series 10"])

    def test_queue_right_click_remove_confirms_target_and_preserves_files(self):
        first, second, third = [self.chapter(f"Chapter {n}") for n in (1, 2, 3)]
        q = self.app.translation_queue
        q.add_paths([first, second, third], "translate")
        self.root.geometry('1024x960')
        self.root.deiconify()
        self.root.update()
        items = tuple(str(id(job)) for job in q.jobs)
        q.tree.selection_set(items[0])

        def right_click(item):
            q.tree.see(item)
            self.root.update()
            x, y, _, height = q.tree.bbox(item)
            q.tree.event_generate('<Button-3>', x=x + 50, y=y + height // 2)

        with mock.patch.object(q.context_menu, 'tk_popup') as popup:
            right_click(items[1])
            popup.assert_called_once()
        self.assertEqual(q.tree.selection(), (items[1],))
        before = self.settings.read_bytes()
        with mock.patch('translation_queue.messagebox.askyesno', return_value=False) as confirm:
            q.context_menu.invoke(0)
            confirm.assert_called_once()
            self.assertIn('1', confirm.call_args.args[1])
        self.assertEqual([j.path for j in q.jobs], [first, second, third])
        self.assertEqual(self.settings.read_bytes(), before)
        with mock.patch('translation_queue.messagebox.askyesno', return_value=True):
            q.context_menu.invoke(0)
        self.assertEqual([j.path for j in q.jobs], [first, third])
        self.assertEqual([r['path'] for r in comic.load_json(self.settings, {})['bt_jobs']], [str(first), str(third)])
        self.root.update()
        q.tree.selection_set(*(str(id(job)) for job in q.jobs))
        with mock.patch.object(q.context_menu, 'tk_popup') as popup:
            q.tree.event_generate('<Button-3>', x=50, y=5)
            q.tree.event_generate('<Button-3>', x=50, y=q.tree.winfo_height() - 4)
            popup.assert_not_called()
        for running, busy in ((True, False), (False, True)):
            q.running, self.app.manga_busy = running, busy
            with mock.patch.object(q.context_menu, 'tk_popup'), \
                    mock.patch('translation_queue.messagebox.askyesno') as confirm:
                right_click(items[0])
                self.assertEqual(q.context_menu.entrycget(0, 'state'), 'disabled')
                q.context_menu.invoke(0)
                q.remove(confirm=True)
                confirm.assert_not_called()
            self.assertEqual(len(q.jobs), 2)
        q.running = self.app.manga_busy = False
        with mock.patch.object(q.context_menu, 'tk_popup'):
            right_click(items[0])
        self.assertEqual(set(q.tree.selection()), {items[0], items[2]})
        with mock.patch('translation_queue.messagebox.askyesno', return_value=True) as confirm:
            q.context_menu.invoke(0)
            self.assertIn('2', confirm.call_args.args[1])
        self.assertEqual(q.jobs, [])
        self.assertEqual(comic.load_json(self.settings, {})['bt_jobs'], [])
        for path in (first, second, third):
            self.assertEqual((path / 'result/1.png').read_bytes(), b'image')

    def test_manga_right_click_deletes_only_confirmed_folder_and_updates_queue(self):
        trash = self.folder / "Recycle Bin"
        trash.mkdir()
        recycle = mock.patch("windows_recycle.recycle_folder", side_effect=lambda path: path.rename(trash / path.name))
        recycle.start()
        self.addCleanup(recycle.stop)
        first, second, third = [self.chapter(f"Chapter {n}") for n in (1, 2, 3)]
        base = self.folder / "Comics"
        other = base / "Other" / "Chapter 1"
        (other / "result").mkdir(parents=True)
        (other / "result/1.png").write_bytes(b"keep")
        self.app.base_path.set(str(base))
        self.app.apply_scan_data(base, self.app.scan_folder_data(base))
        q, tree = self.app.translation_queue, self.app.folder_tree
        q.add_paths([first, second, third, other], "translate")
        self.root.geometry("1024x960")
        self.root.deiconify()
        self.root.update()

        def right_click(path):
            for parent in tree.get_children():
                tree.get_children(parent)
            item = next(key for key, (_, value) in self.app.tree_items.items() if value == path)
            tree.see(item)
            self.root.update()
            x, y, _, height = tree.bbox(item)
            with mock.patch.object(self.app.folder_context_menu, "tk_popup") as popup:
                tree.event_generate("<Button-3>", x=x + 50, y=y + height // 2)
                popup.assert_called_once()
            self.assertEqual(tree.selection(), (item,))

        def wait_for_idle():
            wait_until(self.root, lambda: not self.app.manga_busy, 5, 'not self.app.manga_busy')

        tree.selection_set(*self.app.tree_items)
        right_click(second)
        with mock.patch.object(comic.messagebox, "askyesno", return_value=False) as confirm:
            self.app.folder_context_menu.invoke(0)
            self.assertIn(str(second), confirm.call_args.args[1])
            self.assertIn("將移至資源回收筒", confirm.call_args.args[1])
            self.assertNotIn("永久刪除", confirm.call_args.args[1])
            self.assertEqual(confirm.call_args.kwargs["default"], comic.messagebox.NO)
        self.assertTrue(second.exists())
        self.assertEqual(len(q.jobs), 4)
        for running, busy in ((True, False), (False, True)):
            q.running, self.app.manga_busy = running, busy
            right_click(second)
            with mock.patch.object(comic.messagebox, "askyesno") as confirm:
                self.assertEqual(self.app.folder_context_menu.entrycget(0, "state"), "disabled")
                self.app.folder_context_menu.invoke(0)
                self.app.confirm_delete_folder("chapter", second, base)
                confirm.assert_not_called()
        q.running = self.app.manga_busy = False
        right_click(second)
        with mock.patch.object(comic.messagebox, "askyesno", return_value=True), \
                mock.patch.object(comic, "delete_manga_folder", side_effect=PermissionError("locked")), \
                mock.patch.object(comic.messagebox, "showerror") as error:
            self.app.folder_context_menu.invoke(0)
            wait_for_idle()
            self.assertIn("locked", error.call_args.args[1])
        self.assertTrue(second.exists())
        self.assertEqual(len(q.jobs), 4)
        right_click(second)
        # Changing selection after opening the menu must not change the target.
        tree.selection_set(next(key for key, (_, value) in self.app.tree_items.items() if value == first))
        with mock.patch.object(comic.messagebox, "askyesno", return_value=True), \
                mock.patch.object(comic.messagebox, "showerror") as error, \
                mock.patch.object(self.app, "scan_folder_data", side_effect=AssertionError("full library rescan")):
            self.app.folder_context_menu.invoke(0)
            wait_for_idle()
            error.assert_not_called()
        self.assertFalse(second.exists())
        self.assertEqual([Path(item[0]) for item in self.app.folders], [other, first, third])
        self.assertEqual((trash / "Chapter 2/result/1.png").read_bytes(), b"image")
        self.assertEqual([job.path for job in q.jobs], [first, third, other])
        self.assertNotIn(second, [path for _, path in self.app.tree_items.values()])

        self.app.search_text.set("Chapter 1")
        self.root.after_cancel(self.app.search_after)
        self.app.apply_filter()
        self.assertNotIn(third, [path for _, path in self.app.tree_items.values()])
        right_click(first.parent)
        with mock.patch.object(comic.messagebox, "askyesno", return_value=True) as confirm:
            self.app.folder_context_menu.invoke(0)
            self.assertIn("包含搜尋未顯示的章節", confirm.call_args.args[1])
            wait_for_idle()
        self.assertFalse(first.parent.exists())
        self.assertEqual((trash / "Series/Chapter 3/result/1.png").read_bytes(), b"image")
        self.assertEqual((other / "result/1.png").read_bytes(), b"keep")
        self.assertEqual([job.path for job in q.jobs], [other])
        self.assertEqual([row["path"] for row in comic.load_json(self.settings, {})["bt_jobs"]], [str(other)])
        with mock.patch.object(self.app.folder_context_menu, "tk_popup") as popup:
            tree.event_generate("<Button-3>", x=50, y=5)
            tree.event_generate("<Button-3>", x=50, y=tree.winfo_height() - 4)
            popup.assert_not_called()
        self.app.apply_scan_data(other.parent, self.app.scan_folder_data(other.parent))
        right_click(other.parent)
        self.assertEqual(self.app.folder_context_menu.entrycget(0, "state"), "disabled")

    def double_click(self, x, y, timestamp):
        tree = self.app.folder_tree
        for event, offset in (("<ButtonPress-1>", 0), ("<ButtonRelease-1>", 10),
                              ("<ButtonPress-1>", 50), ("<ButtonRelease-1>", 60)):
            tree.event_generate(event, x=x, y=y, time=timestamp + offset)
        self.root.update()

    def test_double_click_adds_only_clicked_chapter_with_derived_action_and_deduplicates(self):
        from comic_core import load_json
        first, second = self.chapter("Chapter 1"), self.chapter("Chapter 2")
        base = self.folder / "Comics"
        self.app.apply_scan_data(base, self.app.scan_folder_data(base))
        tree, q = self.app.folder_tree, self.app.translation_queue
        parent = tree.get_children()[0]
        tree.item(parent, open=True)
        children = tree.get_children(parent)
        tree.selection_set(*children)
        self.app.work_tabs.select(self.app.settings_tab)
        self.root.deiconify()
        self.root.update()
        (first / "result/1.png").unlink()  # Chapter 1 still needs translating; Chapter 2 is translated.
        (first / "1.png").write_bytes(b"source")
        x, y, _, height = tree.bbox(children[1])
        self.double_click(x + 80, y + height // 2, 10000)
        self.assertEqual([(j.path, j.action) for j in q.jobs], [(second, "export")])
        self.assertEqual(self.app.work_tabs.select(), str(self.app.queue_tab))
        self.double_click(x + 80, y + height // 2, 11000)
        self.assertEqual(len(q.jobs), 1)
        saved = load_json(self.settings, {})["bt_jobs"]
        self.assertEqual([(r["path"], r["action"]) for r in saved], [(str(second), "export")])
        x, y, _, height = tree.bbox(children[0])
        self.double_click(x + 80, y + height // 2, 12000)
        self.assertEqual([(j.path, j.action) for j in q.jobs], [(second, "export"), (first, "translate")])

    def test_double_click_series_heading_empty_space_and_busy_chapter_do_not_add(self):
        chapter = self.chapter("Chapter 1")
        base = self.folder / "Comics"
        self.app.apply_scan_data(base, self.app.scan_folder_data(base))
        tree = self.app.folder_tree
        parent = tree.get_children()[0]
        tree.item(parent, open=True)
        child = tree.get_children(parent)[0]
        self.root.deiconify()
        self.root.update()
        x, y, _, height = tree.bbox(parent)
        self.double_click(x + 80, y + height // 2, 20000)
        self.assertFalse(tree.item(parent, "open"))
        self.double_click(100, 5, 21000)
        self.double_click(100, tree.winfo_height() - 3, 22000)
        tree.item(parent, open=True)
        self.root.update()
        self.app.set_manga_busy(True)
        x, y, _, height = tree.bbox(child)
        self.double_click(x + 80, y + height // 2, 23000)
        self.assertEqual(self.app.translation_queue.jobs, [])

    def test_cancelled_predecessor_cannot_be_bypassed(self):
        chapter = self.chapter("Chapter 1")
        q = self.app.translation_queue
        self.app.komga_path.set(str(self.folder / 'Komga'))
        q.jobs = [Job(chapter, "export", "cancelled"), Job(chapter, "cleanup")]
        with mock.patch.object(comic.messagebox, "showerror") as error:
            self.assertTrue(q.validate())
        error.assert_not_called()
        with mock.patch("translation_queue.threading.Thread") as worker, mock.patch.object(q, "confirm_cleanup", return_value=True):
            q.start()
        self.assertEqual(worker.call_args.kwargs["kwargs"]["blocked_jobs"], {0})
        q.running = False
        self.app.set_manga_busy(False)

    def test_pending_file_total_tracks_jobs_retries_removal_and_rescan(self):
        first, second = self.chapter("Chapter 1"), self.chapter("Chapter 2")
        for chapter, names in ((first, ("1.png", "2.JPG", "3.webp")), (second, ("1.png", "2.jpeg"))):
            for name in names:
                (chapter / name).touch()
            (chapter / "notes.txt").touch()
        q = self.app.translation_queue
        q.add_paths([first, second], "translate")
        q.add_paths([first], "export")
        self.wait_counts(q)
        self.assertIn("待翻譯 5 頁", q.summary.get())
        q.active_jobs = tuple(q.jobs)
        q.events.put(("status", 0, "running", ""))
        with mock.patch("translation_queue.image_count", side_effect=AssertionError("status must not rescan")):
            q.poll()
        self.wait_counts(q)
        self.assertIn("待翻譯 2 頁", q.summary.get())
        q.events.put(("status", 0, "failed", "synthetic failure"))
        q.poll()
        q.tree.selection_set(str(id(q.jobs[0])))
        q.retry()
        self.wait_counts(q)
        self.assertIn("待翻譯 5 頁", q.summary.get())
        q.tree.selection_set(str(id(q.jobs[1])))
        q.remove()
        self.wait_counts(q)
        self.assertIn("待翻譯 3 頁", q.summary.get())
        q.add_paths([self.folder / "missing"], "translate")
        self.wait_counts(q)
        self.assertIn("待翻譯 3 頁（1 項無法計數）", q.summary.get())
        with mock.patch("translation_queue.image_count", side_effect=PermissionError("synthetic denied")):
            q.render(refresh_counts=True)
            self.wait_counts(q)
        self.assertIn("2 項無法計數", q.summary.get())
        (first / "4.png").touch()
        base = self.folder / "Comics"
        self.app.scan_events.put(("done", base, self.app.scan_folder_data(base)))
        self.app.poll_scan_events()
        self.wait_counts(q)
        self.assertIn("待翻譯 4 頁（1 項無法計數）", q.summary.get())

    def test_translation_completion_opens_final_location_once(self):
        from queue_worker import run_jobs
        from fake_bt import translating
        chapter = self.chapter("Chapter 1, 測試")
        (chapter / "1.png").write_bytes(b"source")
        q = self.app.translation_queue
        self.assertFalse(q.open_after_completion.get())
        for opening, exporting in ((False, False), (False, True), (True, False), (True, True)):
            q.open_after_completion.set(opening)
            with self.subTest(opening=opening, exporting=exporting), \
                    mock.patch("queue_worker.translator_command", return_value=([], self.folder, None)), \
                    mock.patch("queue_worker.run_translation", side_effect=translating()), \
                    mock.patch("translation_queue.os.startfile") as startfile, \
                    mock.patch("translation_queue.subprocess.Popen") as explorer:
                q.add_paths([chapter], "translate")
                q.active_jobs = tuple(q.jobs)
                run_jobs(q.active_jobs, dict(bt_path="installed", bt_config="", bt_export=exporting),
                         str(self.folder / "Komga"), True, q.stop, q.events.put)
                q.poll()
                self.assertEqual(q.jobs[0].status, "done")
                if not opening:
                    startfile.assert_not_called()
                    explorer.assert_not_called()
                elif exporting:
                    archive = self.folder / "Komga" / "Series" / f"{chapter.name}.cbz"
                    self.assertTrue(archive.is_file())
                    explorer.assert_called_once_with(f'explorer.exe /select,"{archive}"')
                    startfile.assert_not_called()
                else:
                    startfile.assert_called_once_with(chapter / "result")
                    explorer.assert_not_called()
                q.start()  # Already completed jobs must not reopen their results.
                self.assertEqual(startfile.call_count + explorer.call_count, int(opening))

    def test_open_completed_folder_checkbox_is_saved_and_restored(self):
        self.assertFalse(self.app.translation_queue.open_after_completion.get())
        for expected in (True, False):
            q = self.app.translation_queue
            switch = q.step_buttons["open_after"]
            self.assertEqual(switch.cget("text"), "完成後開啟資料夾")
            switch.invoke()
            self.assertIs(comic.load_json(self.settings, {})["bt_open_after_completion"], expected)
            self.app.set_manga_busy(True)
            self.assertTrue(switch.instate(["disabled"]))
            self.app.set_manga_busy(False)
            self.root.update_idletasks()
            for handle in self.root.tk.call("after", "info"):
                self.root.tk.call("after", "cancel", handle)
            self.root.destroy()
            self.root = self.new_window()
            self.root.withdraw()
            self.app = comic.FileAggregatorApp(self.root)
            self.assertIs(self.app.translation_queue.open_after_completion.get(), expected)

    def test_result_open_failure_does_not_interrupt_queue_completion(self):
        q = self.app.translation_queue
        q.open_after_completion.set(True)
        chapter = self.chapter("Chapter 1")
        q.add_paths([chapter], "translate")
        q.active_jobs = tuple(q.jobs)
        q.running = True
        self.app.set_manga_busy(True)
        for event in (("status", 0, "done", ""), ("result", chapter / "result"), ("done",)):
            q.events.put(event)
        with mock.patch("translation_queue.os.startfile", side_effect=OSError("cannot open")), \
                mock.patch("translation_queue.messagebox.showwarning") as warning:
            q.poll()
        warning.assert_called_once()
        self.assertIn(str(chapter / "result"), warning.call_args.args[1])
        self.assertEqual(q.jobs[0].status, "done")
        self.assertFalse(q.running)
        self.assertFalse(self.app.manga_busy)

    def test_translation_errors_skip_automatic_export_and_cleanup(self):
        from queue_worker import run_jobs
        from fake_bt import translating
        chapter = self.chapter("Chapter 1")
        (chapter / "1.png").write_bytes(b"source")
        q = self.app.translation_queue
        q.add_paths([chapter], "translate")
        q.active_jobs = tuple(q.jobs)
        diagnostic = "[ERROR  ] trans_llm:_translate:1385 - LLM translation failed: unexpected keyword"
        with mock.patch("queue_worker.translator_command", return_value=([], self.folder, None)), \
                mock.patch("queue_worker.run_translation", side_effect=translating(diagnostic)), \
                mock.patch("queue_worker.export_chapter") as export, \
                mock.patch("queue_worker.clear_work_folders") as cleanup, \
                mock.patch("translation_queue.os.startfile"):
            run_jobs(q.active_jobs, dict(bt_path="installed", bt_config="", bt_export=True, bt_cleanup=True),
                     str(self.folder / "Komga"), True, q.stop, q.events.put)
            q.poll()
        export.assert_not_called()
        cleanup.assert_not_called()
        self.assertEqual(q.jobs[0].status, "done_warning")
        self.assertIn("翻譯過程出現錯誤，略過自動匯出與清理；請檢查結果後再手動匯出", q.jobs[0].error)

    def test_completed_anomaly_is_visible_persisted_and_can_be_retried(self):
        from comic_core import load_json
        from queue_worker import run_jobs
        from fake_bt import translating
        chapter = self.chapter("Chapter 1")
        (chapter / "1.png").write_bytes(b"source")
        q = self.app.translation_queue
        q.add_paths([chapter], "translate")
        q.active_jobs = tuple(q.jobs)
        with mock.patch("queue_worker.translator_command", return_value=([], self.folder, None)), \
                mock.patch("queue_worker.run_translation", side_effect=translating("exit=3221225477")), \
                mock.patch("translation_queue.os.startfile"):
            run_jobs(q.active_jobs, dict(bt_path="installed", bt_config=""), "", True, q.stop, q.events.put)
            q.poll()
        self.assertEqual(q.jobs[0].status, "done_warning")
        self.assertEqual(q.tree.set(str(id(q.jobs[0])), "status"), "完成需檢查")
        self.assertIn("3221225477", q.jobs[0].error)
        self.assertEqual(load_json(self.settings, {})["bt_jobs"][0]["status"], "done_warning")
        q.tree.selection_set(str(id(q.jobs[0])))
        q.retry()
        self.assertEqual((q.jobs[0].status, q.jobs[0].error), ("pending", ""))

    def test_progress_times_fit(self):
        case = WorkflowTests()
        with mock.patch.object(comic, 'load_json', return_value={}):
            case.setUp()
        try:
            root, q = case.root, case.app.translation_queue
            root.deiconify()
            popup = q.bt_bars['OCR'].winfo_toplevel()
            popup.geometry('760x340')
            for name, eta in zip(q.bt_bars, ('12:34', '25:01:01', None, '00:00')):
                q.bt_progress[name] = (10, 1234, 12340, eta, True)
                q.bt_elapsed[name] = 100
                q.time_labels[name].set('累計 25:01:01')
                q.show_bt_progress(name)
            q.show_run_progress(True)
            root.update()
            self.assertIn('00:12:34', q.bt_labels['Text Detection'].get())
            self.assertIn('25:01:01', q.bt_labels['OCR'].get())
            self.assertIn('估算中', q.bt_labels['Inpaint'].get())
            self.assertIn('1,234/12,340', q.bt_labels['Translation'].get())
            q.show_bt_progress('Translation', '失敗')
            self.assertIn('{0}/{1} 頁｜{2}'.format('1,234', '12,340', '失敗'),
                          q.bt_labels['Translation'].get())
            for widget in q.bt_bars['OCR'].master.winfo_children():
                self.assertTrue(widget.winfo_ismapped())
                self.assertLessEqual(widget.winfo_rootx() + widget.winfo_width(),
                                     popup.winfo_rootx() + popup.winfo_width())
                self.assertLessEqual(widget.winfo_rooty() + widget.winfo_height(),
                                     popup.winfo_rooty() + popup.winfo_height())
        finally:
            case.tearDown()



    def test_long_selection_details_keep_lists_stable_and_allow_copy(self):
        self.root.geometry('1024x780')
        self.root.deiconify()
        q = self.app.translation_queue
        self.app.folder_details.set('short')
        q.selection_details.set('short')
        self.root.update()
        heights = (self.app.folder_tree.winfo_height(), q.tree.winfo_height())
        content = '漫畫 / Manga / 漫画 ' * 100 + '\n' + '錯誤原因 ' * 200
        self.app.folder_details.set(content)
        q.selection_details.set(content)
        self.root.update()
        self.assertEqual((self.app.folder_tree.winfo_height(), q.tree.winfo_height()), heights)
        self.assertTrue(self.app.folder_tree.winfo_ismapped())
        self.assertTrue(q.tree.winfo_ismapped())
        for text in (self.app.folder_details_label, q.selection_label):
            self.assertEqual(str(text.cget('state')), 'disabled')
            self.assertEqual(text.get('1.0', 'end-1c'), content)
            text.insert('end', 'must not edit')
            self.assertEqual(text.get('1.0', 'end-1c'), content)
            text.focus_force()
            text.event_generate('<Control-a>')
            text.event_generate('<Control-c>')
            self.root.update()
            self.assertEqual(self.root.clipboard_get(), content)
            text.yview_moveto(1)
            self.assertGreater(text.yview()[0], 0)
        self.assertTrue(q.history_button.winfo_ismapped())


    def test_main_actions_fit_small_windows(self):
        case = WorkflowTests()
        with mock.patch.object(comic, 'load_json', return_value={}):
            case.setUp()
        try:
            root, app = case.root, case.app
            q = app.translation_queue
            q.add_paths([case.chapter(f'Chapter {i}') for i in range(1, 4)])
            q.jobs[0].status, q.jobs[0].error = 'failed', 'Selected model is at capacity'
            q.render()
            q.tree.selection_set(str(id(q.jobs[0])))
            q.update_controls()
            root.geometry('820x640')
            root.deiconify()
            root.update()
            widgets = (app.library_menu, app.enqueue_button,
                       q.start_button, q.stop_button,
                       q.operations_button, q.history_button, q.zoom_button)
            self.assertTrue(q.tree.bbox(str(id(q.jobs[-1]))))  # every queued job stays visible
            for widget in widgets:
                self.assertTrue(widget.winfo_ismapped())
                self.assertGreaterEqual(widget.winfo_width(), widget.winfo_reqwidth())
                self.assertGreaterEqual(widget.winfo_rootx(), root.winfo_rootx())
                self.assertLessEqual(widget.winfo_rootx() + widget.winfo_width(),
                                     root.winfo_rootx() + root.winfo_width())
                self.assertLessEqual(widget.winfo_rooty() + widget.winfo_height(),
                                     root.winfo_rooty() + root.winfo_height())
            self.assertLessEqual(app.folder_tree.column('#0', 'width') + app.folder_tree.column('pages', 'width'),
                                 app.folder_tree.winfo_width())
            app.panes.sashpos(0, 180)
            root.update()
            self.assertTrue(app.enqueue_button.winfo_ismapped())
            app.panes.sashpos(0, 430)
            root.update()
            for widget in (app.enqueue_button, q.history_button, q.zoom_button):
                self.assertGreaterEqual(widget.winfo_width(), widget.winfo_reqwidth())
                self.assertLessEqual(widget.winfo_rootx() + widget.winfo_width(),
                                     root.winfo_rootx() + root.winfo_width())
        finally:
            case.tearDown()


    def test_schedule_notices_new_delete_options(self):
        q = self.app.translation_queue
        for variable in (q.cleanup_result, q.remove_series, self.app.export_webp):
            before = q.scheduler.options()
            variable.set(not variable.get())
            self.assertNotEqual(q.scheduler.options(), before)

    def test_library_cleanup_waits_for_the_queue(self):
        q = self.app.translation_queue
        menu = self.app.tools_menu
        cleanup = menu.index('立即清理已匯出快取')
        q.running = True
        q.update_controls()
        self.assertEqual(menu.entrycget(cleanup, 'state'), 'disabled')
        with mock.patch.object(self.app, 'set_manga_busy') as busy, \
                mock.patch.object(comic.messagebox, 'askyesno') as ask:
            self.app.confirm_cleanup()
        busy.assert_not_called()
        ask.assert_not_called()
        q.running = False
        q.update_controls()
        self.assertEqual(menu.entrycget(cleanup, 'state'), 'normal')

    def test_layout_fits_standard_desktop(self):
        self.root.geometry('1024x780')
        self.root.deiconify()
        self.app.work_tabs.select(self.app.queue_tab)
        self.root.update()
        self.root.update_idletasks()
        footer = self.app.translation_queue.history_button
        self.assertTrue(footer.winfo_ismapped())
        self.assertLessEqual(footer.winfo_rooty() - self.root.winfo_rooty() + footer.winfo_reqheight(), 780)
        self.assertEqual(len(self.app.work_tabs.tabs()), 4)
        q = self.app.translation_queue
        self.app.work_tabs.select(q.accounts_tab)
        self.root.update()
        remove = q.account_buttons[-1]
        self.assertTrue(remove.winfo_ismapped())
        self.assertLessEqual(remove.winfo_rooty() - self.root.winfo_rooty() + remove.winfo_height(), 780)
        # Notifications sit at the end of the Settings page, which scrolls to reach them.
        n = self.app.translation_queue.notifications
        self.assertIs(n.box.master, self.app.settings_body)
        self.app.work_tabs.select(self.app.settings_tab)
        self.root.update()
        self.app.settings_canvas.yview_moveto(1)
        self.root.update()
        self.assertTrue(n.test_button.winfo_ismapped())
        self.assertLessEqual(n.test_button.winfo_rooty() - self.root.winfo_rooty() + n.test_button.winfo_height(), 780)
        self.assertGreaterEqual(n.test_button.winfo_rooty(), self.app.settings_canvas.winfo_rooty())

    def test_window_resize_grip_expands_queue_and_keeps_minimum_size(self):
        # Keep both sizes inside the 1024x768 desktop used by Windows CI.
        self.root.geometry('820x640+10+10')
        self.root.deiconify()
        self.root.update()
        grip, tree = self.app.window_grip, self.app.translation_queue.tree
        self.assertEqual(self.root.resizable(), (1, 1))
        self.assertTrue(grip.winfo_ismapped())
        initial_width, initial_height = tree.winfo_width(), tree.winfo_height()
        x, y = grip.winfo_rootx() + 2, grip.winfo_rooty() + 2
        grip.event_generate('<ButtonPress-1>', x=2, y=2, rootx=x, rooty=y)
        grip.event_generate('<B1-Motion>', x=162, y=82, rootx=x + 160, rooty=y + 80)
        grip.event_generate('<ButtonRelease-1>', x=162, y=82, rootx=x + 160, rooty=y + 80)
        self.root.update()
        self.assertEqual((self.root.winfo_width(), self.root.winfo_height()), (980, 720))
        self.assertGreater(tree.winfo_width(), initial_width)
        self.assertGreater(tree.winfo_height(), initial_height)
        self.root.geometry('600x400')
        self.root.update()
        self.assertEqual((self.root.winfo_width(), self.root.winfo_height()), (820, 640))

    def test_zoom_reversal_preserves_motion_and_resized_target(self):
        self.root.geometry('1024x780')
        self.root.deiconify()
        self.root.update()
        q, panes = self.app.translation_queue, self.app.panes
        panes.sashpos(0, 300)
        self.root.update()
        with self.fake_sash_clock() as (advance, finish):
            self.app.pane_zoom.animate(0)
            advance(.06)
            before = panes.sashpos(0)
            self.app.pane_zoom.animate(300)
            advance(.005)
            self.assertLess(panes.sashpos(0), before, 'reversal must decelerate existing motion first')
            ratio = 300 / panes.winfo_width()
            self.root.geometry('900x700')
            self.root.update()
            finish()
            self.assertAlmostEqual(panes.sashpos(0) / panes.winfo_width(), ratio, delta=.002)

    def test_zoom_defers_column_and_wrapping_reflow(self):
        path = self.chapter('Chapter 1')
        self.app.apply_scan_data(path.parent.parent, self.app.scan_folder_data(path.parent.parent))
        tree = self.app.folder_tree
        tree.selection_set(tree.get_children()[0])
        self.app.on_tree_select()
        self.root.geometry('1024x780')
        self.root.deiconify()
        self.root.update()
        q = self.app.translation_queue
        height = self.app.folder_details_label.winfo_reqheight()
        with mock.patch.object(q.tree, 'column', wraps=q.tree.column) as columns, \
                self.fake_sash_clock() as (advance, finish):
            self.app.pane_zoom.toggle()
            advance(.06)
            self.assertIsNotNone(self.app.pane_zoom.after)
            self.assertFalse(any('width' in call.kwargs for call in columns.call_args_list))
            self.assertEqual(self.app.folder_details_label.winfo_reqheight(), height)
            finish()
            self.assertTrue(any('width' in call.kwargs for call in columns.call_args_list))

    def test_queue_can_expand_restore_and_resize_with_progress_open(self):
        self.root.geometry('1024x780')
        self.root.deiconify()
        self.root.update()
        q, panes = self.app.translation_queue, self.app.panes
        panes.sashpos(0, 300)
        q.show_run_progress(True)
        self.root.update()
        before = q.tree.winfo_width()
        ratio = panes.sashpos(0) / panes.winfo_width()
        self.assertEqual(q.zoom_button.cget('text'), '放大佇列')
        with self.fake_sash_clock() as (advance, finish):
            q.zoom_button.invoke()
            self.assertEqual(q.zoom_button.cget('text'), '還原佇列大小')
            self.assertIsNotNone(self.app.pane_zoom.after)
            finish()
            self.assertEqual(panes.sashpos(0), 0)
            self.assertGreater(q.tree.winfo_width(), before)
            self.assertTrue(q.bt_bars['OCR'].winfo_ismapped())
            self.assertTrue(q.tree.winfo_ismapped())
            self.root.geometry('900x700')
            self.root.update()
            self.assertEqual(panes.sashpos(0), 0)
            q.zoom_button.invoke()
            self.assertEqual(q.zoom_button.cget('text'), '放大佇列')
            finish()
            self.assertAlmostEqual(panes.sashpos(0) / panes.winfo_width(), ratio, delta=.01)
            # Rapid reversal resumes from the current frame and restores the same ratio.
            self.app.pane_zoom.toggle()
            advance()
            self.app.pane_zoom.toggle()
            finish()
            self.assertAlmostEqual(panes.sashpos(0) / panes.winfo_width(), ratio, delta=.01)
        panes.sashpos(0, 200)
        self.root.update()
        self.assertEqual(panes.sashpos(0), 200)
        self.app.pane_zoom.toggle()
        handle = self.app.pane_zoom.after
        self.assertIsNotNone(handle)
        panes.event_generate('<ButtonPress-1>', x=panes.sashpos(0), y=10)
        panes.event_generate('<ButtonRelease-1>', x=panes.sashpos(0), y=10)
        self.assertIsNone(self.app.pane_zoom.after)
        self.assertIsNone(self.app.pane_zoom.restore_ratio)
        self.assertEqual(self.app.pane_zoom.velocity, 0)
        self.assertNotIn(handle, self.root.tk.call('after', 'info'))
        panes.sashpos(0, 200)
        self.root.update()
        self.assertEqual(panes.sashpos(0), 200)
        self.app.pane_zoom.toggle()
        handle = self.app.pane_zoom.after
        with mock.patch.object(self.app, 'save_settings', return_value=True), \
                mock.patch.object(self.root, 'destroy') as destroy:
            self.app.close()
            destroy.assert_called_once()
        self.assertIsNone(self.app.pane_zoom.after)
        self.assertNotIn(handle, self.root.tk.call('after', 'info'))


    def test_queue_details_preserve_library_and_queue_space(self):
        self.root.geometry('980x720')
        self.root.deiconify()
        self.root.update()
        q, panes = self.app.translation_queue, self.app.panes
        panes.sashpos(0, 335)
        self.root.update()
        # Stage progress appears with the first run, below the queue list and the footer buttons.
        grid = q.bt_bars['OCR'].master
        self.assertFalse(grid.winfo_ismapped())
        q.show_run_progress(True)
        self.root.update()
        self.assertTrue(grid.winfo_ismapped())
        initial = (panes.sashpos(0), q.tree.winfo_width(), q.tree.winfo_height())
        self.assertTrue(self.app.enqueue_button.winfo_ismapped())
        # One button row, between the queue list and the progress.
        self.assertLess(q.tree.winfo_rooty(), q.history_button.winfo_rooty())
        self.assertEqual(q.history_button.master, q.start_button.master)
        self.assertLess(q.history_button.winfo_rooty(), grid.winfo_rooty())
        q.history_button.invoke()
        self.root.update()
        self.assertTrue(q.history_window.winfo_exists())
        q.history_window.withdraw()
        self.assertEqual((panes.sashpos(0), q.tree.winfo_width(), q.tree.winfo_height()), initial)


    def test_progress_section_stays_open_and_keeps_receiving_updates(self):
        q = self.app.translation_queue
        self.root.geometry('980x720')
        self.root.deiconify()
        self.root.update()
        # Reserve queue space so expanded content is visible on small CI desktops.
        self.app.panes.sashpos(0, 120)
        self.root.update()
        progress_grid = q.bt_bars['OCR'].master
        self.assertFalse(progress_grid.winfo_ismapped())  # Hidden until the first run.
        self.assertTrue(q.tree.winfo_ismapped())
        self.app.set_manga_busy(True)
        q.running, q.started_at = True, 100
        self.assertFalse(q.history_button.instate(['disabled']))
        self.assertTrue(q.history_button.winfo_ismapped())
        for event in [('bt_progress', 'OCR', 50, 24, 48, '01:00'),
                      ('stage_time', 0, 'OCR', 60),
                      ('stage', '匯出', 10), ('done',)]:
            q.events.put(event)
        with mock.patch('translation_queue.time.monotonic', return_value=220):
            q.poll()
        self.root.update_idletasks()
        self.assertTrue(progress_grid.winfo_ismapped())
        self.assertEqual(q.bt_bars['OCR']['value'], 50)
        self.assertIn('24/48', q.bt_labels['OCR'].get())
        self.assertIn('00:01:00', q.time_labels['OCR'].get())
        self.assertIn('00:02:00', q.elapsed_label.get())
        self.assertTrue(q.stage.winfo_ismapped())

    def test_window_size_survives_close_and_progress_restarts_open(self):
        self.root.geometry('900x700')
        self.root.deiconify()
        self.root.update()
        self.app.close()
        saved = comic.load_json(self.settings, {})
        self.assertEqual(saved['window_size'], [900, 700])
        self.assertIs(saved['window_maximized'], False)
        self.root = self.new_window()
        self.app = comic.FileAggregatorApp(self.root)
        self.root.update()
        self.assertEqual((self.root.winfo_width(), self.root.winfo_height()), (900, 700))
        q = self.app.translation_queue
        # A fresh start shows no run bars until something runs.
        self.assertFalse(q.bt_bars['OCR'].master.winfo_ismapped())
        self.assertFalse(q.total.winfo_ismapped())
    def test_secondary_actions_add_path_summary_komga_and_ntfy_url(self):
        import translation_queue
        q = self.app.translation_queue
        chapter = self.folder / 'Series' / 'Chapter 1'
        chapter.mkdir(parents=True)
        with mock.patch.object(translation_queue.filedialog, 'askdirectory', return_value=''):
            q.add_directory()
        self.assertEqual(q.jobs, [])
        with mock.patch.object(translation_queue.filedialog, 'askdirectory', return_value=str(chapter)):
            q.add_directory()
        self.assertEqual([job.path for job in q.jobs], [chapter])
        # Only History and Zoom remain next to Operations; the full summary is shown in the footer.
        self.assertEqual([button.cget('text') for button in q.navigation_buttons[1:]], ['歷史紀錄', '放大佇列'])
        self.assertTrue(q.summary_preview.get().startswith('佇列 1 項 · 待執行 1'))
        komga = self.folder / 'Komga'
        with mock.patch.object(comic.filedialog, 'askdirectory', return_value=str(komga)):
            self.app.browse_komga()
        self.assertEqual(comic.load_json(self.settings, {})['komga_path'], str(komga))
        ntfy = q.notifications
        ntfy.server.set('https://ntfy.example/ ')
        ntfy.topic.set('comics')
        ntfy.copy_url()
        self.assertEqual(self.root.clipboard_get(), 'https://ntfy.example/comics')
        ntfy.server.set('not a url')
        ntfy.copy_url()
        self.assertTrue(ntfy.status.get().startswith('NTFY_CONFIG'))
        self.assertEqual(self.root.clipboard_get(), 'https://ntfy.example/comics')

    def test_every_button_and_menu_entry_runs_without_error(self):
        import subprocess, translation_queue
        from tkinter import filedialog, messagebox, simpledialog
        for series in ('Alpha', 'Beta'):
            for number in (1, 2):
                chapter = self.folder / 'lib' / series / f'Chapter {number}'
                chapter.mkdir(parents=True)
                (chapter / '1.png').write_bytes(b'x')
        errors = []
        self.root.report_callback_exception = lambda kind, error, trace: errors.append(''.join(__import__('traceback').format_exception(kind, error, trace)))
        dialogs = {name: mock.patch.object(messagebox, name, return_value=False)
                   for name in ('showinfo', 'showwarning', 'showerror', 'askyesno', 'askokcancel', 'askyesnocancel')}
        # Dialogs answer cancel and nothing external starts; a real run is covered by the worker tests.
        with (mock.patch.object(filedialog, 'askdirectory', return_value=''),
              mock.patch.object(filedialog, 'askopenfilename', return_value=''),
              mock.patch.object(filedialog, 'asksaveasfilename', return_value=''),
              mock.patch.object(simpledialog, 'askstring', return_value=None),
              mock.patch.object(tk.Misc, 'wait_window', lambda self, window=None: None),
              mock.patch.object(tk.Misc, 'grab_set', lambda self: None),
              mock.patch.object(subprocess, 'Popen'), mock.patch.object(comic.os, 'startfile', create=True),
              mock.patch.object(translation_queue.TranslationQueue, 'start')):
            for patch in dialogs.values():
                patch.start()
            try:
                self.app.base_path.set(str(self.folder / 'lib'))
                self.app.load_folders()
                wait_until(self.root, lambda: not self.app.manga_busy and self.app.folder_tree.get_children(), 10,
                           'library scan to finish')
                q = self.app.translation_queue
                q.add_paths([self.folder / 'lib' / 'Alpha' / 'Chapter 1', self.folder / 'lib' / 'Beta' / 'Chapter 2'], 'translate')
                for series in self.app.folder_tree.get_children():
                    self.app.folder_tree.item(series, open=True)
                    self.app.load_series_children(series)
                windows = [self.root]
                for opener in (q.open_history, q.scheduler.show):
                    before = set(self.root.winfo_children())
                    opener()
                    self.root.update()
                    windows += set(self.root.winfo_children()) - before

                def actions(widget):
                    for child in widget.winfo_children():
                        if child.winfo_class() in ('TButton', 'TCheckbutton'):
                            yield child.cget('text'), child.invoke
                        if isinstance(child, tk.Menu) and child.index('end') is not None:
                            for index in range(child.index('end') + 1):
                                if child.type(index) in ('command', 'checkbutton', 'radiobutton'):
                                    yield child.entrycget(index, 'label'), lambda menu=child, index=index: menu.invoke(index)
                        yield from actions(child)
                count = 0
                for window in windows:
                    for label, invoke in list(actions(window)):
                        chapters = [item for item, (kind, _) in self.app.tree_items.items() if kind != 'series']
                        if chapters:
                            self.app.folder_tree.selection_set(chapters[:2])
                        if q.tree.get_children():
                            q.tree.selection_set(q.tree.get_children()[:1])
                        self.root.update()
                        invoke()
                        self.root.update()
                        count += 1
                        self.assertEqual(errors, [], label)
            finally:
                for patch in dialogs.values():
                    patch.stop()
        self.assertGreater(count, 80)

    def test_window_size_is_saved_in_96_dpi_pixels(self):
        with mock.patch.object(ui_theme, 'SCALE', 1.25), mock.patch.object(self.root, 'state', return_value='normal'):
            self.assertEqual((ui_theme.px(4), ui_theme.px(4, 0)), (5, (5, 0)))
            self.app.remember_window_size(mock.Mock(widget=self.root, width=1125, height=875))
        self.assertEqual(self.app.window_size, [900, 700])
    @unittest.skipUnless(comic.os.name == 'nt', 'Windows maximized state')
    def test_maximized_window_keeps_normal_size_through_minimize_and_restart(self):
        self.root.geometry('900x700')
        self.root.deiconify()
        self.root.update()
        self.root.state('zoomed')
        self.root.update()
        self.root.iconify()
        self.root.update()
        self.app.close()
        saved = comic.load_json(self.settings, {})
        self.assertEqual(saved['window_size'], [900, 700])
        self.assertIs(saved['window_maximized'], True)
        self.root = self.new_window()
        self.app = comic.FileAggregatorApp(self.root)
        self.root.update()
        self.assertEqual(self.root.state(), 'zoomed')
        self.root.state('normal')
        self.root.update()
        self.assertEqual((self.root.winfo_width(), self.root.winfo_height()), (900, 700))

    def test_history_columns_fit_without_horizontal_scrolling(self):
        self.app.translation_queue.open_history()
        window = self.app.translation_queue.history_window
        for width in (820, 1500, 1120, 820):
            window.geometry(f"{width}x700")
            self.root.update()
            columns = window.tree['displaycolumns']
            self.assertTrue({'status', 'jobs', 'elapsed'}.issubset(columns))
            total = sum(window.tree.column(key, 'width') for key in ('#0', *columns))
            self.assertLessEqual(total, window.tree.winfo_width())
            self.assertEqual(window.tree.xview(), (0.0, 1.0))
            if width == 1500:
                self.assertIn('end', columns)
                self.assertIn('error_reason', columns)
                self.assertLess(window.tree.column('#0', 'width'), window.tree.winfo_width() // 2)
            if width == 820:
                self.assertNotIn('error_reason', columns)

    def test_history_period_shortcuts_fill_dates_and_detail_tables_fit(self):
        from datetime import date, timedelta
        self.app.translation_queue.open_history()
        window = self.app.translation_queue.history_window
        today = date.today()
        with mock.patch.object(window, 'refresh') as refresh:
            window.set_period(6)
            self.assertEqual((window.start.get(), window.end.get()),
                             ((today - timedelta(days=6)).isoformat(), today.isoformat()))
            window.set_period(None)
            self.assertEqual((window.start.get(), window.end.get()), ('', ''))
            window.nametowidget(window.period['menu']).invoke(1)
            self.assertEqual(window.period.cget('text'), '期間：近 7 天')
            self.assertEqual(window.start.get(), (today - timedelta(days=6)).isoformat())
        self.assertEqual(refresh.call_count, 3)
        table = window.detail_tables['basic']
        self.assertFalse(table.column('field', 'stretch'))
        self.assertTrue(table.column('value', 'stretch'))
        window.geometry('1200x700')
        self.root.update()
        bars = [child for child in table.master.winfo_children() if isinstance(child, tk.ttk.Scrollbar)]
        self.assertEqual(len(bars), 2)
        self.assertFalse(any(bar.winfo_ismapped() for bar in bars))  # Empty table: nothing to scroll.

    def test_history_grand_totals_stay_at_bottom_and_ignore_filters_and_selection(self):
        from queue_history import save_run
        for index in range(2):
            record = dict(id=f'run-{index}', started_at=f'2026-09-1{index + 3}', saved_at='2026-09-15',
                          status='done', elapsed_seconds=3600, jobs=[dict(
                              path=f'Chapter {index}', action='export', status='done')])
            save_run(self.app.history_path, record)
        self.app.translation_queue.open_history()
        window = self.app.translation_queue.history_window
        self.root.update()
        totals = lambda: {key: var.get() for key, var in window.total_counts.items()}
        expected = {'runs': '2', 'jobs': '2', 'elapsed': '02:00:00'}
        self.assertEqual(totals(), expected)
        self.assertIn('全部 2 批 · 完成 2 項 · 累計 02:00:00', window.note.get())
        window.tree.selection_set('run-0')
        window.show_details()
        self.assertEqual(totals(), expected)
        window.keyword.set('Chapter 0')
        window.start.set('2026-09-13')
        window.end.set('2026-09-13')
        window.refresh()
        self.assertEqual(len(window.tree.get_children()), 1)
        self.assertEqual(totals(), expected)
        window.keyword.set('no matching folder')
        window.refresh()
        self.assertEqual(window.tree.get_children(), ())
        self.assertEqual(totals(), expected)
        window.geometry('820x480')
        self.root.update()
        self.assertGreater(window.totals.winfo_rooty(), window.details.winfo_rooty())
        self.assertLessEqual(window.totals.winfo_rooty() + window.totals.winfo_height(),
                             window.winfo_rooty() + window.winfo_height())
        record.update(id='run-2')
        save_run(self.app.history_path, record)
        window.refresh()
        self.assertEqual(window.total_counts['runs'].get(), '3')
        window.refresh()
        self.assertEqual(window.total_counts['runs'].get(), '3')

    def test_history_counts_only_completed_jobs_in_stopped_batch(self):
        from queue_history import save_run
        statuses = ('done', 'done_warning', 'pending', 'running', 'failed', 'blocked', 'cancelled')
        record = dict(id='stopped', started_at='2026-09-23', status='cancelled', jobs=[
            dict(path=f'Chapter {index}', action='translate', status=status)
            for index, status in enumerate(statuses)])
        save_run(self.app.history_path, record)
        original = self.app.history_path.read_bytes()
        self.app.translation_queue.open_history()
        window = self.app.translation_queue.history_window
        self.assertEqual(window.tree.heading('jobs', 'text'), '完成數')
        self.assertEqual(window.tree.set('stopped', 'jobs'), '2')
        self.assertEqual(window.total_counts['jobs'].get(), '2')
        fields = dict(window.detail_tables['basic'].item(row, 'values')
                      for row in window.detail_tables['basic'].get_children())
        self.assertEqual(fields['完成數'], '2')
        window.load_children('stopped')
        self.assertEqual(len(window.tree.get_children('stopped')), len(statuses))
        self.assertEqual(self.app.history_path.read_bytes(), original)

    def test_history_records_checkpoints_failures_and_survives_restart(self):
        from queue_history import find_runs
        from queue_worker import run_jobs
        from fake_bt import save_results
        first, second = self.chapter('Chapter 1'), self.chapter('Chapter 2')
        for chapter in (first, second):
            (chapter / '1.png').write_bytes(b'source')
        q = self.app.translation_queue
        q.add_paths([first, second], 'translate')
        with mock.patch.object(q, 'validate', return_value=True), mock.patch('translation_queue.threading.Thread'):
            q.start()
        checkpoints = []
        count = 0

        def translate(*_args, **kwargs):
            nonlocal count
            count += 1
            kwargs['timing']('OCR', 20)
            kwargs['timing']('Translation', 30)
            if count == 2:
                raise RuntimeError('translation failed after stage timing')
            save_results(kwargs['chapter'])

        def emit(event):
            q.events.put(event)
            # Tk only on the main thread: a chapter's export runs on a worker while the next one translates.
            if event[0] == 'total' and threading.current_thread() is threading.main_thread():
                q.poll()
                checkpoints.append(find_runs(self.app.history_path)[0])

        with mock.patch('queue_worker.translator_command', return_value=([], self.folder, None)), \
                mock.patch('queue_worker.run_translation', side_effect=translate):
            # The single-phase executor each parallel worker runs; it needs no BallonsTranslator config.
            run_jobs(q.active_jobs, dict(q.settings(), bt_workflow='normal'), '', True, q.stop, emit)
        q.poll()
        self.assertEqual(checkpoints[0]['status'], 'running')
        self.assertEqual(checkpoints[0]['jobs'][0]['status'], 'done')
        stored = find_runs(self.app.history_path)
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0]['status'], 'done_warning')
        self.assertEqual([job['status'] for job in stored[0]['jobs']], ['done', 'failed'])
        self.assertIsNotNone(stored[0]['finished_at'])
        for job in stored[0]['jobs']:
            self.assertIsNotNone(job['started_at'])
            self.assertGreaterEqual(job['elapsed_seconds'], 0)
            self.assertEqual(job['stage_seconds']['OCR'], 20)
        q.clear_completed()
        self.assertEqual(len(find_runs(self.app.history_path)), 1)
        self.root.update_idletasks()
        for handle in self.root.tk.call('after', 'info'):
            self.root.tk.call('after', 'cancel', handle)
        self.root.destroy()
        self.root = self.new_window()
        self.root.withdraw()
        self.app = comic.FileAggregatorApp(self.root)
        q = self.app.translation_queue
        q.history_button.invoke()
        window = q.history_window
        self.assertEqual(len(window.tree.get_children()), 1)
        batch = window.tree.get_children()[0]
        self.assertFalse(window.tree.item(batch, 'open'))
        window.load_children(batch)
        folder = window.tree.get_children(batch)[1]
        self.assertEqual(window.tree.set(folder, 'status'), '失敗')
        window.tree.item(batch, open=True)
        window.tree.selection_set(folder)
        window.show_details()
        self.assertIn(str(second), detail_values(window))
        self.assertNotIn(str(first), detail_values(window))
        self.assertNotIn('translation failed after stage timing', detail_values(window))
        self.assertIn('未能分類', detail_values(window))
        self.assertIn('00:00:20', detail_values(window))
        window.keyword.set('not in history')
        window.refresh()
        self.assertEqual(window.tree.get_children(), ())
        window.keyword.set('Chapter 2')
        window.refresh()
        self.assertEqual(len(window.tree.get_children()), 1)
        self.app.set_manga_busy(True)
        self.assertFalse(q.history_button.instate(['disabled']))
        self.app.set_manga_busy(False)

    def test_history_save_failure_prevents_start_and_preserves_failed_checkpoint_for_retry(self):
        import sqlite3
        from queue_history import find_runs
        chapter = self.chapter('Chapter 1')
        q = self.app.translation_queue
        q.add_paths([chapter], 'translate')
        with mock.patch.object(q, 'validate', return_value=True), \
                mock.patch('translation_queue.threading.Thread') as thread, \
                mock.patch('translation_queue.save_run', side_effect=sqlite3.OperationalError('read only')), \
                mock.patch('translation_queue.messagebox.showerror') as error:
            q.start()
            self.assertFalse(q.running)
            thread.assert_not_called()
            error.assert_called_once()
        with mock.patch.object(q, 'validate', return_value=True), mock.patch('translation_queue.threading.Thread'):
            q.start()
        for event in (('status', 0, 'done', ''), ('job_time', 0, '2026-09-13T01:00:00+08:00', '2026-09-13T01:00:05+08:00', 5),
                      ('total', 1), ('run_time', '2026-09-13T01:00:00+08:00', '2026-09-13T01:00:05+08:00', 5), ('done',)):
            q.events.put(event)
        with mock.patch('translation_queue.save_run', side_effect=sqlite3.OperationalError('disk full')), \
                mock.patch('translation_queue.messagebox.showerror') as error:
            q.poll()
        error.assert_called_once()
        self.assertTrue(q.stop.is_set())
        self.assertTrue(q.history_save_failed)
        self.assertFalse(q.running)
        q.jobs[0].status = 'pending'
        with mock.patch.object(q, 'validate', return_value=False):
            q.start()
        stored = find_runs(self.app.history_path)
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0]['status'], 'cancelled')
        self.assertEqual(stored[0]['jobs'][0]['status'], 'done')
        self.assertEqual(stored[0]['elapsed_seconds'], 5)

    def test_pause_resume_keeps_one_batch_and_excludes_waiting_time(self):
        from queue_history import find_runs
        q = self.app.translation_queue
        self.app.komga_path.set(str(self.folder / 'Komga'))
        q.add_paths([self.chapter('Chapter 1'), self.chapter('Chapter 2')], 'cleanup')
        with mock.patch('translation_queue.threading.Thread') as worker, \
                mock.patch.object(q, 'notify_run') as notify, \
                mock.patch('translation_queue.time.monotonic', return_value=100) as clock:
            q.start(cleanup_confirmed=True)
            batch_id = q.history_run['id']
            q.events.put(('status', 0, 'running', ''))
            q.poll()
            self.assertEqual(q.stop_button.cget('text'), '停止')
            q.stop_button.invoke()  # First press: pause after the current chapter.
            self.assertTrue(q.pause_requested.is_set())
            self.assertFalse(q.stop.is_set())
            self.assertEqual(q.stop_button.cget('text'), '立即停止')
            self.assertEqual(q.start_button.cget('text'), '繼續佇列')
            self.assertFalse(q.start_button.instate(['disabled']))
            q.start_button.invoke()  # Cancel a pending pause without starting another worker.
            self.assertFalse(q.pause_requested.is_set())
            self.assertEqual(q.stop_button.cget('text'), '停止')
            q.stop_button.invoke()
            for event in [('bt_progress', 'OCR', 100, 2, 2, '00:00'), ('stage_time', 0, 'OCR', 5),
                          ('status', 0, 'done', ''),
                          ('job_time', 0, 'start', 'end', 5), ('total', 1), ('paused', 105)]:
                q.events.put(event)
            clock.return_value = 105
            q.poll()
            self.assertTrue(q.running)
            self.assertTrue(self.app.manga_busy)
            self.assertEqual([job.status for job in q.active_jobs], ['done', 'pending'])
            self.assertEqual(q.label.get(), '已暫停；按「繼續佇列」恢復')
            self.assertFalse(q.stop_button.instate(['disabled']))
            self.assertEqual(q.action_states['重試'], 'disabled')
            notify.assert_not_called()
            clock.return_value = 1000
            q.poll()
            self.assertIn('00:00:05', q.elapsed_label.get())
            self.assertIn('｜2.50 秒／頁', q.bt_labels['OCR'].get())
            stored = find_runs(self.app.history_path)
            self.assertEqual(len(stored), 1)
            self.assertEqual(stored[0]['status'], 'running')
            self.assertEqual(stored[0]['elapsed_seconds'], 5)
            q.start_button.invoke()
            self.assertFalse(q.pause_requested.is_set())
            self.assertEqual(q.history_run['id'], batch_id)
            self.assertEqual(worker.call_count, 1)
            q.events.put(('resumed', 895))
            q.poll()
            q.poll()
            self.assertIn('00:00:05', q.elapsed_label.get())
            for event in [('status', 1, 'running', ''), ('status', 1, 'done', ''),
                          ('job_time', 1, 'resume', 'end', 5), ('total', 2),
                          ('run_time', '2026-09-15T00:00:00+08:00', '2026-09-15T00:15:05+08:00', 10), ('done',)]:
                q.events.put(event)
            clock.return_value = 1005
            q.poll()
            self.assertFalse(q.running)
            self.assertFalse(q.pause_requested.is_set())
            self.assertIsNone(q.paused_at)
            self.assertFalse(self.app.manga_busy)
            self.assertIn('00:00:10', q.elapsed_label.get())
            self.assertEqual(q.total['value'], 2)
            notify.assert_called_once()
            stored = find_runs(self.app.history_path)
            self.assertEqual(len(stored), 1)
            self.assertEqual((stored[0]['id'], stored[0]['status'], stored[0]['elapsed_seconds']), (batch_id, 'done', 10))

    def test_stop_button_pauses_first_then_stops_and_start_names_a_selection(self):
        q = self.app.translation_queue
        q.add_paths([self.chapter('Chapter 1'), self.chapter('Chapter 2'), self.chapter('Chapter 3')], 'translate')
        q.update_controls()
        self.assertEqual(q.start_button.cget('text'), '開始執行')
        q.tree.selection_set(str(id(q.jobs[0])), str(id(q.jobs[2])))
        q.update_controls()
        self.assertEqual(q.start_button.cget('text'), '執行選取（2 項）')
        q.clear_selection()
        self.assertEqual(q.start_button.cget('text'), '開始執行')
        self.assertTrue(q.stop_button.instate(['disabled']))
        with mock.patch.object(q, 'validate', return_value=True), mock.patch('translation_queue.threading.Thread'):
            q.start()
        q.stop_button.invoke()
        self.assertTrue(q.pause_requested.is_set())
        self.assertFalse(q.stop.is_set())
        q.stop_button.invoke()
        self.assertTrue(q.stop.is_set())
        self.assertEqual(q.label.get(), '佇列停止中')
        self.assertTrue(q.stop_button.instate(['disabled']))
        q.events.put(('done',))
        q.poll()
        self.assertFalse(q.running)

    def test_elapsed_time_accumulates_per_job_and_freezes_on_completion(self):
        from translation_queue import elapsed_text
        self.assertEqual(elapsed_text(90061), '25:01:01')
        q = self.app.translation_queue
        q.running, q.started_at = True, 100
        for event in [('stage_time', 0, 'OCR', 120), ('stage_time', 0, 'OCR', 119),
                      ('stage_time', 1, 'OCR', 60), ('stage_time', 0, 'Translation', 30), ('done',)]:
            q.events.put(event)
        with mock.patch('translation_queue.time.monotonic', return_value=3761):
            q.poll()
        self.assertIn('01:01:01', q.elapsed_label.get())
        self.assertIn('00:03:00', q.time_labels['OCR'].get())
        self.assertIn('00:00:30', q.time_labels['Translation'].get())
        with mock.patch('translation_queue.time.monotonic', return_value=9000):
            q.poll()
        self.assertIn('01:01:01', q.elapsed_label.get())

    def test_cancelled_pending_jobs_do_not_overwrite_stage_owner_or_terminal(self):
        q = self.app.translation_queue
        q.jobs = [Job(self.folder / 'Chapter 1', 'translate'),
                  Job(self.folder / 'Chapter 2', 'translate')]
        q.active_jobs = tuple(q.jobs)
        q.render()
        for event in [('status', 0, 'running', ''), ('bt_reset', 10, {}),
                      ('bt_progress', 'Text Detection', 100, 10, 10, '00:00'),
                      ('bt_progress', 'OCR', 50, 5, 10, '00:30'),
                      ('status', 0, 'cancelled', 'stop'),
                      ('stage_time', 0, 'OCR', 20),
                      ('status', 1, 'cancelled', 'stop')]:
            q.events.put(event)
        q.poll()
        self.assertIn('｜完成', q.bt_labels['Text Detection'].get())
        self.assertIn('｜已停止', q.bt_labels['OCR'].get())
        self.assertNotIn('剩餘', q.bt_labels['OCR'].get())
        self.assertIn('｜未執行', q.bt_labels['Translation'].get())
        # A late report for this same stopped worker must not restore its ETA.
        q.events.put(('bt_progress', 'OCR', 60, 6, 10, '00:20'))
        q.poll()
        self.assertIn('｜已停止', q.bt_labels['OCR'].get())

    def test_phase_crash_reports_failure_instead_of_manual_stop(self):
        first = self.chapter('Chapter 1')
        q = self.app.translation_queue
        q.add_paths([first], 'translate')
        with mock.patch.object(q, 'validate', return_value=True), mock.patch('translation_queue.threading.Thread'):
            q.start()
        message = '翻譯流程異常中止：RuntimeError: worker exploded'
        q.stop.set()  # The worker sets stop when a phase crashes.
        q.events.put(('phase_event', 'translate', ('status', 0, 'failed', message)))
        q.events.put(('phase_failed', 'translate', message))
        q.events.put(('done',))
        q.poll()
        self.assertEqual(q.jobs[0].status, 'failed')
        self.assertEqual(q.jobs[0].error, message)
        self.assertEqual(q.label.get(), '佇列異常中止：' + message)
        from queue_history import find_runs
        self.assertEqual(find_runs(self.app.history_path)[0]['status'], 'failed')

    def test_manual_stop_returns_interrupted_job_to_the_next_start(self):
        first, second = self.chapter('Chapter 1'), self.chapter('Chapter 2')
        q = self.app.translation_queue
        q.add_paths([first, second], 'translate')
        with mock.patch.object(q, 'validate', return_value=True), mock.patch('translation_queue.threading.Thread'):
            q.start()
        q.request_stop()
        for event in [('status', 0, 'done', ''), ('status', 1, 'running', ''),
                      ('status', 1, 'cancelled', '已停止'), ('done',)]:
            q.events.put(event)
        q.poll()
        self.assertEqual([job.status for job in q.jobs], ['done', 'pending'])
        self.assertEqual(q.jobs[1].error, '')
        self.assertEqual(q.start_targets(), (q.jobs[1],))
        from queue_history import find_runs
        run = find_runs(self.app.history_path)[0]
        self.assertEqual(run['status'], 'cancelled')

    def test_parallel_cancel_and_pause_preserve_independent_progress(self):
        q = self.app.translation_queue
        q.jobs = [Job(self.folder / 'Chapter 1', 'translate'),
                  Job(self.folder / 'Chapter 2', 'translate'),
                  Job(self.folder / 'Chapter 3', 'translate')]
        q.active_jobs = tuple(q.jobs)
        q.render()
        q.running, q.started_at = True, 100
        for phase, index, name in [('translate', 0, 'Translation'), ('prepare', 1, 'OCR')]:
            for event in [('status', index, 'running', ''), ('bt_reset', 10, {}),
                          ('bt_progress', name, 50, 5, 10, '00:30')]:
                q.events.put(('phase_event', phase, event))
        q.events.put(('phase_event', 'prepare', ('status', 2, 'cancelled', 'stop')))
        q.poll()
        self.assertIn('剩餘 00:00:30', q.bt_labels['OCR'].get())
        q.events.put(('phase_event', 'prepare', ('status', 1, 'failed', 'error')))
        q.poll()
        self.assertIn('｜失敗', q.bt_labels['OCR'].get())
        self.assertIn('剩餘 00:00:30', q.bt_labels['Translation'].get())
        q.events.put(('paused', 130))
        q.poll()
        self.assertIn('｜已暫停', q.bt_labels['Translation'].get())
        self.assertIn('｜失敗', q.bt_labels['OCR'].get())
        q.events.put(('resumed', 30))
        q.poll()
        self.assertIn('剩餘 00:00:30', q.bt_labels['Translation'].get())
        self.assertIn('｜失敗', q.bt_labels['OCR'].get())
        q.request_stop()
        self.assertIn('停止中', q.label.get())
        q.events.put(('stage', 'Translation', 60))
        q.poll()
        self.assertIn('停止中', q.label.get())


    def test_four_stage_progress_remains_independent_and_resets_per_job(self):
        from queue_worker import BT_STAGES
        q = self.app.translation_queue
        q.jobs = [Job(self.folder / "Chapter 1", "translate"), Job(self.folder / "Chapter 2", "translate")]
        q.active_jobs = tuple(q.jobs)
        q.render()
        for event in (("status", 0, "running", ""), ("bt_reset", 100, dict.fromkeys(BT_STAGES, True)),
                      ("bt_progress", "Text Detection", 90, 90, 100, "00:10"),
                      ('stage_time', 0, 'Text Detection', 45),
                      ("bt_progress", "OCR", 60, 60, 100, "01:30"),
                      ('stage_time', 0, 'OCR', 150),
                      ("bt_progress", "Inpaint", 55, 55, 100, "02:00"),
                      ('stage_time', 0, 'Inpaint', 0),
                      ("bt_progress", "Translation", 40, 40, 100, "12:34"),
                      ('stage_time', 0, 'Translation', 7200)):
            q.events.put(event)
        q.poll()
        self.assertEqual([q.bt_bars[name]["value"] for name in BT_STAGES], [90, 60, 55, 40])
        self.assertIn("90/100", q.bt_labels["Text Detection"].get())
        self.assertIn("12:34", q.bt_labels["Translation"].get())
        for name, average in zip(BT_STAGES, ('0.50', '2.50', '<1.00', '180.00')):
            self.assertIn(f'｜{average} 秒／頁', q.bt_labels[name].get())
        q.events.put(("status", 0, "cancelled", "stop"))
        q.poll()
        self.assertIn("已停止", q.bt_labels["Translation"].get())
        self.assertNotIn("12:34", q.bt_labels["Translation"].get())
        self.assertIn('｜180.00 秒／頁', q.bt_labels['Translation'].get())
        q.events.put(("status", 1, "running", ""))
        q.events.put(("bt_reset", 20, {name: name != "OCR" for name in BT_STAGES}))
        q.poll()
        self.assertEqual(q.bt_labels["OCR"].get(), "未啟用")
        self.assertIn("0/20", q.bt_labels["Translation"].get())
        self.assertEqual(q.bt_bars["Text Detection"]["value"], 0)
        self.assertNotIn('秒／頁', q.bt_labels['Translation'].get())
        for event in [('bt_progress', 'Translation', 50, 10, 20, '00:30'),
                      ('stage_time', 1, 'Translation', 30)]:
            q.events.put(event)
        q.poll()
        self.assertIn('｜3.00 秒／頁', q.bt_labels['Translation'].get())
        self.assertIn('02:00:30', q.time_labels['Translation'].get())  # Batch elapsed must not be the numerator.
        # A new report without valid timing must not reuse the previous report's seconds.
        q.events.put(('bt_progress', 'Translation', 75, 15, 20, None))
        q.poll()
        self.assertNotIn('秒／頁', q.bt_labels['Translation'].get())
        for current, seconds, average in ((None, 30, '—'), (0, 30, '—'), (1000, 1, '<0.01')):
            q.events.put(('bt_progress', 'Translation', 0, current, 1000, None))
            q.events.put(('stage_time', 1, 'Translation', seconds))
            q.poll()
            if average == '—':
                self.assertNotIn('秒／頁', q.bt_labels['Translation'].get())
            else:
                self.assertIn(f'｜{average} 秒／頁', q.bt_labels['Translation'].get())

    def test_export_progress_does_not_overwrite_translation_bars(self):
        q = self.app.translation_queue
        q.events.put(("bt_progress", "Translation", 100, 960, 960, "00:00"))
        q.events.put(("stage", "匯出", 50))
        q.poll()
        self.assertEqual(q.stage["value"], 50)
        self.assertEqual(q.stage.winfo_manager(), "pack")
        self.assertEqual(q.bt_bars["Translation"]["value"], 100)
        self.assertIn("960/960", q.bt_labels["Translation"].get())

    def test_dragging_queue_rows_moves_them_before_the_drop_row(self):
        q = self.app.translation_queue
        jobs = [Job(self.chapter(f'Chapter {i}'), 'export') for i in range(5)]
        q.jobs = jobs.copy()
        self.root.geometry('1024x780')
        self.root.deiconify()
        q.render()
        self.root.update()
        q.tree.see(str(id(jobs[0])))  # Opens the collapsed series group.
        q.tree.selection_set([str(id(jobs[i])) for i in (3, 4)])
        self.root.update()
        rows = {i: q.tree.bbox(str(id(jobs[i]))) for i in (1, 4)}
        x, y = rows[4][0] + 20, rows[4][1] + rows[4][3] // 2
        # Pressing a selected row keeps the multi-selection, so both rows move together.
        q.tree.event_generate('<ButtonPress-1>', x=x, y=y)
        self.assertEqual(len(q.tree.selection()), 2)
        target = rows[1][1] + rows[1][3] // 2
        q.tree.event_generate('<B1-Motion>', x=x, y=target, rootx=q.tree.winfo_rootx() + x,
                              rooty=q.tree.winfo_rooty() + target)
        q.tree.event_generate('<ButtonRelease-1>', x=x, y=target)
        self.assertEqual(q.jobs, [jobs[i] for i in (0, 3, 4, 1, 2)])
        self.assertEqual(comic.load_json(self.settings, {})['bt_jobs'][1]['path'], str(jobs[3].path))
        q.move_before('')  # Below the last row: to the end.
        self.assertEqual(q.jobs, [jobs[i] for i in (0, 1, 2, 3, 4)])
        q.running = True
        try:
            q.move_before(str(id(jobs[0])))
            self.assertEqual(q.jobs, jobs)  # The order is fixed while the queue runs.
        finally:
            q.running = False

    def test_library_columns_can_be_shown_and_are_restored(self):
        self.assertEqual(tuple(self.app.folder_tree.cget('displaycolumns')), ('pages',))
        self.app.library_columns['updated'].set(True)
        self.app.library_columns_changed()
        self.assertEqual(tuple(self.app.folder_tree.cget('displaycolumns')), ('updated', 'pages'))
        self.assertEqual(comic.load_json(self.settings, {})['library_columns'], ['updated', 'pages'])
        self.root.destroy()
        self.root = self.new_window()
        self.root.withdraw()
        self.app = comic.FileAggregatorApp(self.root)
        self.assertEqual(tuple(self.app.folder_tree.cget('displaycolumns')), ('updated', 'pages'))

    def test_settings_moves_hint_hides_and_notifications_save_themselves(self):
        q, n = self.app.translation_queue, self.app.translation_queue.notifications
        self.assertEqual(self.app.enqueue_hint.winfo_manager(), 'pack')
        q.add_paths([self.chapter('Chapter 1')])
        self.assertEqual(self.app.enqueue_hint.winfo_manager(), '')
        q.jobs.clear()
        q.update_controls()
        self.assertEqual(self.app.enqueue_hint.winfo_manager(), 'pack')
        # The quota wait belongs to the accounts it governs.
        spinbox = next(w for w in q.controls if w.winfo_class() == 'TSpinbox' and str(w.cget('textvariable'))
                       == str(q.quota_resume_hours))
        self.assertTrue(str(spinbox).startswith(str(q.accounts_tab)))
        texts = []
        def walk(widget):
            for child in widget.winfo_children():
                try:
                    texts.append(str(child.cget('text')))
                except tk.TclError:
                    pass
                walk(child)
        walk(self.root)
        for gone in ('儲存通知設定', '清除', '選項'):
            self.assertNotIn(gone, texts)
        entry = next(child for row in n.box.winfo_children() for child in row.winfo_children()
                     if child.winfo_class() == 'TEntry')
        n.server.set('https://ntfy.example.com')
        entry.event_generate('<FocusOut>')
        self.assertEqual(comic.load_json(self.settings, {})['ntfy_server'], 'https://ntfy.example.com')

    def test_idle_layout_hints_counts_and_indented_steps(self):
        q, app = self.app.translation_queue, self.app
        self.root.geometry('1024x780')
        self.root.deiconify()
        self.root.update()
        # Empty library says what to do; the add button sits under the library list.
        self.assertEqual(app.library_empty.cget('text'), '按「瀏覽」選擇漫畫資料夾')
        self.assertTrue(app.library_empty.winfo_ismapped())
        self.assertTrue(str(app.enqueue_button).startswith(str(app.folder_tree.master.master)))
        # Scrollbars appear only when the list overflows.
        bars = [w for w in q.tree.master.winfo_children() if w.winfo_class() == 'TScrollbar']
        self.assertFalse(any(bar.winfo_ismapped() for bar in bars))
        # Dependent steps are indented under the step that enables them.
        pad = lambda key: int(self.root.tk.splitlist(q.step_buttons[key].grid_info()['padx'])[0])
        self.assertEqual(pad('export'), 0)
        for key in ('webp', 'cleanup', 'remove_series'):
            self.assertGreater(pad(key), 0)
        # One account: a short table instead of six empty rows.
        self.assertEqual(int(q.account_tree.cget('height')), 2)
        # The total bar names its count once a run starts.
        q.total.configure(maximum=39)
        q.set_total(12)
        self.assertEqual(q.total_text.get(), '12 / 39')
        q.jobs = [Job(self.chapter('Chapter 1'), 'translate', 'failed', 'x'),
                  Job(self.chapter('Chapter 2'), 'translate', 'cancelled')]
        q.update_summary()
        self.assertNotIn('失敗', q.summary_preview.get())
        self.assertIn('需處理 2', q.summary_preview.get())
        self.assertIn('失敗 1', q.summary_tooltip.text())
