import tempfile
import threading
import time
import tkinter as tk
import unittest
from pathlib import Path
from unittest import mock

from test_comic_sorting import comic
from queue_worker import Job
from ui_language import set_language
import ui_theme


def detail_values(window):
    return "\n".join(str(value) for table in window.detail_tables.values()
                     for item in table.get_children() for value in table.item(item, 'values'))


class WorkflowTests(unittest.TestCase):
    def test_model_shares_and_averages_use_scope_and_complete_data(self):
        import json
        from queue_history import fill_model_usage

        def record(model, requests, tokens, cost, missing=0, unpriced=0):
            return dict(model=model, requests=requests, total_tokens=tokens, cost=cost,
                        missing_usage_requests=missing, unpriced_requests=unpriced)

        q = self.app.translation_queue
        q.stats_button.invoke()
        table = q.model_usage_table
        q.model_window.update_idletasks()
        self.assertLessEqual(sum(table.column(key, 'width') for key in table['displaycolumns']) + 2,
                             table.winfo_width())

        a = record('a', 2, 300, '0.0000001')
        b = record('b', 1, 900, '0.0000002')
        unknown = dict(record('x', 1, 0, None, missing=1, unpriced=1), models=['x', 'y'])
        fill_model_usage(table, {'OCR': [a], 'translation': [a, b, unknown], 'total': [a, b, unknown]})
        self.assertEqual(table.set(json.dumps(['OCR', 'a']), 'token_share'), '100.00%')
        for scope in ('translation', 'total'):
            row = json.dumps([scope, 'a'])
            self.assertEqual(table.set(row, 'token_share'), '25.00%')
            self.assertEqual(table.set(row, 'request_share'), '50.00%')
            self.assertEqual(table.set(row, 'cost_share'), '33.33%')
            self.assertEqual(table.set(row, 'avg_tokens'), '150.00')
            self.assertEqual(table.set(row, 'avg_cost'), 'US$0.000001')
            other = json.dumps([scope, 'b'])
            self.assertEqual(table.set(other, 'cost_share'), '66.67%')
            self.assertEqual(table.set(other, 'cost'), table.set(row, 'cost'))
            unallocated = json.dumps([scope, ''])
            self.assertEqual(table.set(unallocated, 'request_share'), '25.00%')
            for column in ('cost_share', 'avg_tokens', 'avg_cost'):
                self.assertEqual(table.set(unallocated, column), '—')
        self.assertEqual(a['cost'], '0.0000001')

        fill_model_usage(table, {'translation': [record('a', 2, 300, '1'),
                                                record('a', 1, 0, None, missing=1, unpriced=1),
                                                record('b', 1, 100, '2')]})
        row = json.dumps(['translation', 'a'])
        self.assertEqual(table.set(row, 'avg_tokens'), '150.00')
        self.assertEqual(table.set(row, 'avg_cost'), '—')
        self.assertEqual(table.set(row, 'cost_share'), '33.33%')
        self.assertEqual(table.set(row, 'pricing'), '僅含已知金額')

        fill_model_usage(table, {'translation': [dict(record('a', 2, 300, '1'), cost_incomplete=True)]})
        self.assertEqual(table.set(row, 'avg_cost'), '—')


        fill_model_usage(table, {'total': [record('free', 2, 0, '0'), record('empty', 0, 0, '0')]})
        free, empty = json.dumps(['total', 'free']), json.dumps(['total', 'empty'])
        self.assertEqual(table.set(free, 'request_share'), '100.00%')
        self.assertEqual(table.set(free, 'avg_tokens'), '0.00')
        self.assertEqual(table.set(free, 'avg_cost'), 'US$0.000000')
        for column in ('token_share', 'cost_share'):
            self.assertEqual(table.set(free, column), '—')
        for column in ('avg_tokens', 'avg_cost'):
            self.assertEqual(table.set(empty, column), '—')
        fill_model_usage(table, {})
        self.assertEqual(table.get_children(), ())


    def test_model_statistics_live_and_history_remain_clear_and_exact(self):
        import json
        from queue_worker import parse_bt_request_usage
        from queue_stats import merge_snapshots
        from queue_history import save_run
        from model_pricing import get_price
        q = self.app.translation_queue
        ocr = parse_bt_request_usage('[INFO] ocr_llm:run:1 - LLM token usage: prompt=100, completion=20, total=120, cache_hit=80', 'gpt-4o-mini')
        translation = parse_bt_request_usage('[INFO] trans_llm:run:1 - LLM token usage: prompt=100, completion=20, total=120',
                                             'private-model', get_price('private-model', {'private-model': ['2', '2', '2', '10']}))
        q.usage_records[0, 'OCR'] = ocr
        q.usage_records[0, 'translation'] = translation
        q.usage_records[0, 'total'] = dict(merge_snapshots((ocr, translation)), scope='total')
        q.stats_button.invoke()
        table = q.model_usage_table
        ocr_row = json.dumps(['OCR', 'gpt-4o-mini'])
        translation_row = json.dumps(['translation', 'private-model'])
        self.assertEqual(table.set(ocr_row, 'prompt'), '100')
        self.assertEqual(table.set(ocr_row, 'cache_hit'), '80')
        self.assertEqual(table.set(ocr_row, 'cost'), 'US$0.000021')
        self.assertEqual(len(table.get_children()), 4)
        translation = merge_snapshots((translation, translation))
        q.usage_records[0, 'translation'] = translation
        q.usage_records[0, 'total'] = dict(merge_snapshots((ocr, translation)), scope='total')
        q.show_usage()
        self.assertEqual(table.set(translation_row, 'requests'), '2')
        self.assertEqual(table.set(translation_row, 'cost'), 'US$0.000800')
        with mock.patch.object(table, 'item', wraps=table.item) as update:
            q.show_usage()
        self.assertFalse(any('values' in call.kwargs for call in update.call_args_list))
        usage = {scope: dict(value, cost=str(value['cost']) if value['cost'] is not None else None)
                 for (_index, scope), value in q.usage_records.items()}
        record = dict(id='model-statistics', started_at='2026-10-01T12:00:00', status='done', elapsed_seconds=10,
                      jobs=[dict(path=str(self.folder), action='translate', status='done', usage=usage, stage_seconds={})])
        save_run(self.app.history_path, record)
        q.open_history()
        window = q.history_window
        self.assertEqual(window.total_details.winfo_manager(), '')
        window.toggle_totals()
        self.assertEqual(window.total_details.winfo_manager(), 'pack')
        window.toggle_totals()
        self.assertEqual(window.total_details.winfo_manager(), '')
        window.tree.selection_set('model-statistics')
        window.show_details()
        history_table = window.detail_tables['models']
        self.assertEqual(history_table.set(translation_row, 'cost'), table.set(translation_row, 'cost'))
        self.assertEqual(history_table.set(ocr_row, 'cache_hit'), '80')
        for column, expected in (('token_share', '100.00%'), ('request_share', '100.00%'),
                                 ('cost_share', '100.00%'), ('avg_tokens', '120.00'), ('avg_cost', 'US$0.000400')):
            self.assertEqual(table.set(translation_row, column), expected)
            self.assertEqual(history_table.set(translation_row, column), expected)

        legacy = dict(model='a', models=['a', 'b'], requests=2, total_tokens=240, cost='0.004',
                      missing_usage_requests=0, unpriced_requests=0)
        record['jobs'][0]['usage']['total'] = legacy
        save_run(self.app.history_path, record)
        window.refresh()
        window.tree.selection_set('model-statistics')
        window.show_details()
        unknown = json.dumps(['total', ''])
        self.assertEqual(history_table.set(unknown, 'model'), '模型未分項')
        self.assertEqual(history_table.set(unknown, 'prompt'), '—')
        self.assertEqual(history_table.set(unknown, 'cost'), 'US$0.004000')


    def test_status_batch_updates_controls_and_counts_once(self):
        q = self.app.translation_queue
        q.jobs = [Job(self.folder / f'Chapter {i}', 'translate') for i in range(3)]
        q.active_jobs = tuple(q.jobs)
        q.render()
        for index in range(3):
            q.events.put(('status', index, 'failed', 'synthetic failure'))
            q.events.put(('retry',))
        with mock.patch.object(q, 'update_controls', wraps=q.update_controls) as controls, \
                mock.patch.object(q, 'update_summary', wraps=q.update_summary) as summary:
            q.poll()
        self.assertEqual(controls.call_count, 1)
        self.assertEqual(summary.call_count, 1)
        self.assertIn('失敗 3', q.summary.get())
        self.assertIn('本次重試 3', q.summary.get())

    def test_export_state_error_does_not_count_as_a_failed_chapter(self):
        chapters = [self.folder / 'Chapter 1', self.folder / 'Chapter 2']
        archives = [('created', self.folder / 'output' / f'{i}.cbz') for i in range(2)]
        with mock.patch.object(comic, 'export_chapter', side_effect=archives), \
                mock.patch.object(comic, 'save_json', side_effect=OSError('state write failed')), \
                mock.patch.object(comic, 'clear_work_folders') as cleanup:
            self.app.export_worker(chapters, str(self.folder / 'output'), True)
        done = list(self.app.events.queue)[-1]
        self.assertEqual(done[1], dict(created=2, updated=0, skipped=0, failed=0))
        self.assertIn('state write failed', done[2][0])
        self.assertIsNone(done[4])
        cleanup.assert_not_called()

    def test_statistics_render_once_after_event_batch(self):
        q = self.app.translation_queue
        usage = dict(scope='total', requests=1, total_tokens=10, cost=None,
                     missing_usage_requests=0, unpriced_requests=1)
        q.events.put(('usage', 0, usage))
        q.events.put(('usage', 0, dict(usage, requests=2, total_tokens=20)))
        q.events.put(('jev_stats', 0, dict(calls=1, elapsed_seconds=2)))
        with mock.patch.object(q, 'show_usage', wraps=q.show_usage) as show:
            q.poll()
        show.assert_called_once()
        self.assertIn('20 tokens', q.usage_labels['total'].get())
        self.assertEqual(q.jev_elapsed_label.get(), '00:00:02')

    def test_settings_offer_native_interface_and_keep_jev_controls(self):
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
        self.assertEqual(q.view_menu.entrycget(1, 'label'), 'Jev 統計')
        q.view_menu.invoke(1)
        self.assertTrue(q.jev_window.winfo_exists())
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
        self.assertIn('Manga/Chapter 1', q.label.get())
        self.assertIn('Manga/Chapter 2', q.label.get())
        self.assertEqual(q.tree.set(str(id(q.jobs[1])), 'status'), '前處理中')

    def test_failure_and_retry_summary_updates_from_events(self):
        q = self.app.translation_queue
        q.jobs = [Job(self.folder / 'Chapter 1', 'translate'),
                  Job(self.folder / 'Chapter 2', 'translate', 'blocked')]
        q.active_jobs = tuple(q.jobs)
        q.render()
        q.events.put(('retry',))
        q.events.put(('retry',))
        q.events.put(('status', 0, 'failed', 'timeout'))
        q.poll()
        self.assertIn('失敗 1｜本次重試 2', q.summary.get())
        q.events.put(('status', 0, 'prepared', ''))
        q.poll()
        self.assertIn('失敗 0｜本次重試 2', q.summary.get())

    def test_retry_restores_valid_preprocessing_for_selected_page_range(self):
        from comic_core import save_json, load_json
        from queue_phases import mark_prepared
        q = self.app.translation_queue
        path = self.folder / 'Prepared/Chapter 1'
        path.mkdir(parents=True)
        for name in ('1.png', '2.png'):
            (path / name).write_bytes(b'source')
        save_json(path / 'imgtrans_Chapter 1.json', {'pages': {'1.png': [], '2.png': []}})
        mark_prepared(path, [path / '1.png'])
        q.jobs = [Job(path, 'translate', 'failed', 'timeout', start_page=1, end_page=1),
                  Job(path, 'translate', 'failed', 'timeout'),
                  Job(path, 'cleanup', 'failed', 'error'),
                  Job(path, 'translate', 'failed', 'range', start_page=3)]
        q.render()
        q.retry()
        self.assertEqual([j.status for j in q.jobs], ['prepared', 'pending', 'pending', 'pending'])
        self.assertTrue(all(j.error == '' for j in q.jobs))
        self.assertEqual(load_json(self.settings, {})['bt_jobs'][0]['status'], 'prepared')
        self.assertEqual(q.tree.set(str(id(q.jobs[0])), 'status'), '待翻譯')
        self.assertFalse(q.running)
        (path / '1.png').write_bytes(b'changed source')
        q.jobs[0].status = 'failed'
        q.tree.selection_set(str(id(q.jobs[0])))
        q.retry()
        self.assertEqual(q.jobs[0].status, 'pending')

    def test_phase_modes_restore_prepared_jobs_and_scope_schedules(self):
        from queue_phases import MODES
        from ui_language import tr
        q = self.app.translation_queue
        q.jobs = [Job(self.folder / 'Manga/Chapter 1', 'translate', 'prepared'),
                  Job(self.folder / 'Manga/Chapter 2', 'translate', 'skipped'),
                  Job(self.folder / 'Manga/Chapter 3', 'translate', 'done'),
                  Job(self.folder / 'Manga/Chapter 4', 'export')]
        q.workflow.set(tr(MODES['translate']))
        q.render()
        q.update_controls()
        self.assertEqual(q.start_targets(), tuple(q.jobs[:2]))
        self.assertEqual(str(q.start_button['state']), 'normal')
        self.assertEqual(q.settings()['bt_workflow'], 'translate')
        before = q.scheduler.options()
        q.workflow.set(tr(MODES['prepare']))
        self.assertNotEqual(q.scheduler.options(), before)
        q.cleanup.set(True)
        with mock.patch('translation_queue.messagebox.askyesno') as confirm:
            self.assertTrue(q.confirm_cleanup())
            confirm.assert_not_called()
        self.assertTrue(self.app.save_settings())
        from comic_core import load_json
        settings = load_json(self.settings, {})
        self.assertEqual(settings['bt_workflow'], 'prepare')
        self.assertEqual(settings['bt_jobs'][0]['status'], 'prepared')
        with mock.patch('translation_queue.threading.Thread') as worker:
            for index, (mode, label) in enumerate(zip(MODES, ('開始執行', '開始前處理', '開始翻譯', '開始兩輪', '開始並行'))):
                q.workflow_menu.invoke(index)
                self.assertEqual(q.workflow_mode(), mode)
                self.assertEqual(q.start_button['text'], tr(label))
                self.assertEqual(q.settings()['bt_workflow'], mode)
            worker.assert_not_called()
        q.running = True
        q.update_controls()
        self.assertEqual(str(q.workflow_choice['state']), 'disabled')
        self.assertTrue(all(q.workflow_menu.entrycget(i, 'state') == 'disabled' for i in range(len(MODES))))
        q.running = False

    def test_jev_current_and_history_statistics_preserve_totals(self):
        from queue_history import HistoryWindow, history_totals
        from translation_queue import ACTIONS, STATUSES
        q = self.app.translation_queue
        stats = dict(calls=2, changed_calls=1, cleared_blocks=1, trimmed_blocks=2,
                     kept_blocks=3, removed_characters=9, elapsed_seconds=12.5,
                     cost_nano_usd=187950, estimated_cost_requests=4, unpriced_requests=0)
        usage = dict(requests=4, total_tokens=1500, missing_usage_requests=0, unpriced_requests=4, cost=None)
        q.jev_records[0] = stats
        q.usage_records[0, 'Jev'] = usage
        q.usage_records[0, 'total'] = usage
        q.show_usage()
        self.assertEqual(q.jev_elapsed_label.get(), '00:00:12')
        self.assertEqual(q.usage_table.item('Jev', 'values')[1], '1.50K')
        q.open_jev_stats()
        self.assertEqual(len(q.jev_table.get_children()), 13)
        self.assertEqual(q.jev_table.item(q.jev_table.get_children()[-1], 'values')[1], '00:00:12')
        q.jev_window.destroy()
        record = dict(id='jev', started_at='2026-09-24', status='cancelled', elapsed_seconds=20,
                      jobs=[dict(path='Chapter', action='translate', status='failed', error='',
                                 jev_stats=stats, usage={'Jev': usage, 'total': usage})])
        q.active_jobs = [Job(Path('Chapter'), 'translate', 'failed')]
        q.history_run = record
        self.assertTrue(q.save_history())
        totals = history_totals(self.app.history_path)
        self.assertEqual(totals['elapsed_seconds'], 20)
        self.assertEqual(totals['jev_stats']['elapsed_seconds'], 12.5)
        self.assertEqual(totals['usage_records']['total'], [usage])
        window = HistoryWindow(self.root, self.app.history_path, ACTIONS, STATUSES)
        self.assertEqual(window.totals.item('Jev', 'values')[1], '1.50K')
        self.assertIn('00:00:12', detail_values(window))
        with mock.patch('queue_history.history_totals', return_value=totals) as scan:
            window.change_page(1)
            window.change_page(-1)
            scan.assert_not_called()
            window.refresh()
            scan.assert_called_once()
        self.assertIn('US$0.000187950', detail_values(window))
        window.destroy()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.folder = Path(self.temp.name).resolve()
        self.settings = self.folder / "settings.json"
        self.patch = mock.patch.object(comic, "settings_path", return_value=self.settings)
        self.patch.start()
        self.root = tk.Tk()
        self.root.withdraw()
        self.app = comic.FileAggregatorApp(self.root)

    def tearDown(self):
        for handle in self.root.tk.call("after", "info"):
            self.root.tk.call("after", "cancel", handle)
        self.root.update_idletasks()
        self.root.destroy()
        self.patch.stop()
        self.temp.cleanup()
        set_language("zh-TW")

    def test_direct_operations_notify_once_before_dialog_and_keep_results(self):
        app = self.app
        output = self.folder / 'Chapter 1-2'
        cases = [
            ('aggregate', ('done', output, ([], [])), False, 'done'),
            ('aggregate', ('done', output, ([], ['cleanup denied'])), False, 'failed'),
            ('aggregate', ('error', RuntimeError('merge denied')), False, 'failed'),
            ('aggregate', ('done', output, ([], [])), True, 'done'),
            ('aggregate', ('done', output, ([], ['cleanup denied'])), True, 'failed'),
            ('export', ('done', dict(created=1, updated=0, skipped=0, failed=0), [], str(output), None), False, 'done'),
            ('export', ('done', dict(created=0, updated=0, skipped=0, failed=1), ['export denied'], str(output), None), False, 'failed'),
            ('cleanup', ('cleanup_done', (2, 3, [])), False, 'done'),
            ('cleanup', ('cleanup_done', (2, 3, ['cleanup denied'])), False, 'failed'),
            ('cleanup', ('cleanup_error', RuntimeError('cleanup denied')), False, 'failed'),
        ]
        for operation, event, enqueue, expected in cases:
            with self.subTest(operation=operation, event=event, enqueue=enqueue):
                app.translate_after = enqueue
                app.open_after_export.set(False)
                events = app.aggregate_events if operation == 'aggregate' else app.events
                poll = app.poll_aggregate_events if operation == 'aggregate' else app.poll_events
                with mock.patch.object(app.translation_queue.notifications, 'send') as send, \
                     mock.patch.object(app, 'load_folders'), \
                     mock.patch.object(app.translation_queue, 'add_paths') as add, \
                     mock.patch.object(comic.messagebox, 'showinfo', side_effect=lambda *a, **k: self.assertTrue(send.called)), \
                     mock.patch.object(comic.messagebox, 'showwarning', side_effect=lambda *a, **k: self.assertTrue(send.called)), \
                     mock.patch.object(comic.messagebox, 'showerror', side_effect=lambda *a, **k: self.assertTrue(send.called)):
                    events.put(event)
                    poll()
                    send.assert_called_once()
                    self.assertEqual(send.call_args.args[0], expected)
                    self.assertEqual(send.call_args.args[3], 4 if expected == 'failed' else 3)
                    self.assertEqual(add.called, enqueue)
                    self.assertTrue(events.empty())
        with mock.patch.object(app.translation_queue.notifications, 'send', side_effect=RuntimeError('notification failed')), \
             mock.patch.object(app, 'load_folders'), mock.patch.object(comic.messagebox, 'showinfo') as info:
            app.translate_after = False
            app.aggregate_events.put(('done', output, ([], [])))
            app.poll_aggregate_events()
            info.assert_called_once()
            self.assertFalse(app.manga_busy)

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
        deadline = time.monotonic() + 3
        while q.counting and time.monotonic() < deadline:
            self.root.update()
            time.sleep(.01)
        self.assertFalse(q.counting)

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
                deadline = time.monotonic() + 4
                while q.running and time.monotonic() < deadline:
                    self.root.update()
                    time.sleep(.01)
                self.assertFalse(q.running)
                self.assertTrue(q.stop.is_set())
                self.assertEqual(clean.call_count, 1)
                self.assertEqual([j.status for j in q.jobs], ['done', 'pending'])
            self.assertTrue(load_json(self.settings, {})['bt_jobs'])

    def test_queue_count_cache_skips_disk_on_move_and_refreshes_on_rescan(self):
        q = self.app.translation_queue
        paths = [self.chapter('Chapter 1'), self.chapter('Chapter 2')]
        for path in paths:
            (path / '1.png').touch()
        q.add_paths(paths)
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
        self.assertEqual(q.count_cache[path, 1, None], 3)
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
        q.jobs = [Job(path, 'translate'), Job(path, 'translate', start_page=2, end_page=3)]
        with mock.patch('translation_queue.image_count', side_effect=AssertionError('index must avoid disk reads')):
            q.render(refresh_counts=True)
            self.wait_counts(q)
            self.assertEqual(q.count_cache[path, 1, None], 3)
            self.assertEqual(q.count_cache[path, 2, 3], 2)
        (path / '3.webp').unlink()
        self.app.scan_events.put(('progress', 128))
        self.app.scan_events.put(('progress', 256))
        self.app.scan_events.put(('done', base, self.app.scan_folder_data(base)))
        self.app.poll_scan_events()
        self.wait_counts(q)
        self.assertEqual(q.count_cache[path, 1, None], 2)
        self.assertIsNone(q.count_cache[path, 2, 3])
        (path / '3.webp').touch()
        q.jobs[1].status = 'failed'
        q.tree.selection_set(str(id(q.jobs[1])))
        q.retry()
        self.wait_counts(q)
        self.assertEqual(q.count_cache[path, 1, None], 3)
        self.assertEqual(q.count_cache[path, 2, 3], 2)

    def test_readding_scanned_chapter_refreshes_its_page_index(self):
        q = self.app.translation_queue
        path = self.chapter('Chapter 1')
        (path / '1.png').touch()
        base = path.parent.parent
        self.app.apply_scan_data(base, self.app.scan_folder_data(base))
        q.add_paths([path], 'translate')
        self.wait_counts(q)
        self.assertEqual(q.count_cache[path, 1, None], 1)
        (path / '2.png').touch()
        q.add_paths([path], 'translate')
        self.wait_counts(q)
        self.assertEqual(q.count_cache[path, 1, None], 2)

    def chapter(self, name):
        path = self.folder / "Comics" / "Series" / name
        (path / "result").mkdir(parents=True)
        (path / "result/1.png").write_bytes(b"image")
        return path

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

    def test_queue_group_chapter_and_page_totals_include_completed_and_ranges(self):
        q = self.app.translation_queue
        first, second = self.chapter('Chapter 1'), self.chapter('Chapter 2-3')
        for path in (first, second):
            for number in range(1, 4):
                (path / f'{number}.png').touch()
        q.jobs = [Job(first, 'translate', 'done'), Job(first, 'export'),
                  Job(second, 'translate', start_page=2, end_page=3)]
        q.render()
        self.wait_counts(q)
        series = 'series:' + str(first.parent)
        root = 'path:' + str(first.parent.parent)
        for group in (series, root):
            self.assertEqual(q.tree.set(group, 'kind'), '1 單一｜1 整合')
            self.assertEqual(q.tree.set(group, 'pages'), '5 頁')
        self.assertEqual(q.tree.set(str(id(q.jobs[0])), 'pages'), '3 頁')
        self.assertEqual(q.tree.set(str(id(q.jobs[2])), 'pages'), '2 頁（第 2–3 頁）')
        q.search.set('Chapter 2')
        q.apply_queue_filter()
        self.assertEqual(q.tree.set(series, 'kind'), '0 單一｜1 整合')
        self.assertEqual(q.tree.set(series, 'pages'), '2 頁')
        q.count_cache[(second, 2, 3)] = None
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

    def test_primary_manga_picker_adds_a_range_even_when_library_is_filtered(self):
        app, q = self.app, self.app.translation_queue
        base = self.folder / "Comics"
        paths = []
        for group in ("A", "B"):
            for number in (1, 5, 10, 30):
                path = base / group / "Series" / f"Chapter {number}"
                path.mkdir(parents=True)
                (path / "1.png").write_bytes(b"image")
                if group == "B":
                    paths.append(path)
        app.base_path.set(str(base))
        app.apply_scan_data(base, app.scan_folder_data(base))
        self.assertEqual(set(app.manga_choice.cget("values")), {str(Path("A/Series")), str(Path("B/Series"))})
        app.search_text.set(str(base / "A/Series"))
        time.sleep(.22)
        self.root.update()
        self.assertEqual(len(app.folder_tree.get_children()), 1)
        app.search_text.set("not yet applied")
        app.work_tabs.select(app.settings_tab)
        app.manga_choice.set(str(Path("B/Series")))
        app.manga_choice.event_generate("<<ComboboxSelected>>")
        self.root.update()
        self.assertEqual(app.search_text.get(), "")
        self.assertIsNone(app.search_after)
        self.assertEqual(app.selected_tree_item()[1], base / "B/Series")
        self.assertEqual(app.work_tabs.select(), str(app.queue_tab))
        app.range_start.set("2")
        app.range_end.set("3")
        time.sleep(.22)
        self.root.update()
        self.assertEqual((app.range_start.get(), app.range_end.get()), ("2", "3"))
        q.action.set(comic.tr("匯出"))
        with mock.patch.object(q, "start") as start:
            app.add_range_button.invoke()
            app.add_range_button.invoke()
            self.assertEqual([(job.path, job.action) for job in q.jobs], [(path, "export") for path in paths[1:3]])
            app.range_start.set("4")
            app.range_end.set("")
            app.add_range_button.invoke()
            self.assertEqual([job.path for job in q.jobs], paths[1:])
            start.assert_not_called()
        q.running = True
        q.update_controls()
        for widget in (app.manga_choice, app.add_range_button, app.add_selected_button,
                       app.aggregate_button, app.aggregate_translate_button):
            self.assertTrue(widget.instate(["disabled"]))
        q.running = False
        q.update_controls()
        self.assertTrue(app.manga_choice.instate(["readonly"]))
        self.assertFalse(app.add_range_button.instate(["disabled"]))
        self.assertFalse(app.aggregate_button.instate(["disabled"]))
        app.folder_tree.selection_set(())
        app.on_tree_select()
        for widget in (app.add_range_button, app.aggregate_button, app.aggregate_translate_button):
            self.assertTrue(widget.instate(["disabled"]), str(widget))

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
        for pick in (lambda: (app.manga_choice.set(str(Path("B/Series"))), app.choose_series()),
                     lambda: app.select_all_chapters(base / "B" / "Series", base)):
            app.search_text.set(str(base / "A" / "Series"))
            app.apply_filter()
            self.assertIsNone(app.search_after)
            self.assertEqual(len(app.folder_tree.get_children()), 1)
            pick()
            self.assertEqual(app.search_text.get(), "")
            self.assertEqual(len(app.folder_tree.get_children()), 2)
        self.assertEqual(app.selected_chapters(), paths[2:])
        leaves = [item for parent in app.folder_tree.get_children() for item in app.folder_tree.get_children(parent)
                  if app.tree_items[item][1] in (paths[0], paths[3])]
        app.folder_tree.selection_set(leaves)
        app.on_tree_select()
        for entry in (app.start_entry, app.end_entry, app.aggregate_start_entry, app.aggregate_end_entry):
            self.assertEqual(str(entry.cget("state")), "disabled")
        self.assertFalse(app.add_range_button.instate(["disabled"]))
        app.add_range_button.invoke()
        self.assertEqual({job.path for job in q.jobs}, {paths[0], paths[3]})
        app.folder_tree.selection_set(app.folder_tree.get_children())
        app.on_tree_select()
        self.assertEqual(str(app.aggregate_start_entry.cget("state")), "normal")
        with mock.patch("translation_queue.messagebox.showwarning") as warning:
            app.add_range_button.invoke()
        warning.assert_not_called()
        self.assertEqual(sorted(job.path for job in q.jobs), sorted(paths))
        self.assertEqual(q.context_menu.entrycget(1, "label"), "重試")

    def test_merge_is_a_reusable_tool_window_outside_main_tabs(self):
        app, q = self.app, self.app.translation_queue
        self.root.geometry("820x640")
        self.root.deiconify()
        self.root.update()
        tabs = app.work_tabs.tabs()
        self.assertNotIn(str(app.aggregate_tab), tabs)
        self.assertEqual(app.aggregate_window.state(), "withdrawn")
        menu = self.root.nametowidget(app.library_menu.cget("menu"))
        index = next(i for i in range(menu.index("end") + 1) if menu.entrycget(i, "label") == comic.tr("章節整合"))
        menu.invoke(index)
        self.root.update()
        popup = app.aggregate_window
        self.assertTrue(app.aggregate_button.winfo_ismapped())
        app.range_start.set("2")
        self.root.tk.call(popup.protocol("WM_DELETE_WINDOW"))
        self.assertEqual(popup.state(), "withdrawn")
        q.options_menu.invoke("end")
        self.root.update()
        self.assertIs(app.aggregate_window, popup)
        self.assertEqual(app.range_start.get(), "2")
        self.assertEqual(app.work_tabs.tabs(), tabs)
        self.assertEqual(app.work_tabs.select(), str(app.queue_tab))


    def test_add_number_range_uses_series_indices_and_open_end(self):
        q = self.app.translation_queue
        paths = [self.chapter(name) for name in ('Chapter 1', 'Chapter 5', 'Chapter 10-20', 'Chapter 30')]
        base = self.folder / 'Comics'
        self.app.base_path.set(str(base))
        self.app.apply_scan_data(base, self.app.scan_folder_data(base))
        parent = self.app.folder_tree.get_children()[0]
        self.app.folder_tree.selection_set(parent)
        self.app.on_tree_select()
        def set_range(start, end):
            for entry, value in ((self.app.start_entry, start), (self.app.end_entry, end)):
                entry.delete(0, 'end')
                entry.insert(0, value)
        set_range('2', '3')
        with mock.patch.object(q, 'start') as start:
            q.add_number_range()
            self.assertEqual([job.path for job in q.jobs], paths[1:3])
            set_range('3', '')
            q.add_number_range()
            self.assertEqual([job.path for job in q.jobs], paths[1:])
            start.assert_not_called()
        with mock.patch('translation_queue.messagebox.showwarning') as warning:
            for first, last in (('0', '2'), ('4', '2'), ('2', '9'), ('bad', '3'), ('', '')):
                set_range(first, last)
                q.add_number_range()
            self.assertEqual(warning.call_count, 5)
            self.assertEqual([job.path for job in q.jobs], paths[1:])
        set_range('1', '1')
        q.running = True
        q.add_number_range()
        q.running = False
        self.assertEqual([job.path for job in q.jobs], paths[1:])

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

    def test_range_enter_enqueues_once_and_respects_busy_controls(self):
        paths = [self.chapter(f'Chapter {i}') for i in (1, 2, 3)]
        base = self.folder / 'Comics'
        self.app.base_path.set(str(base))
        self.app.apply_scan_data(base, self.app.scan_folder_data(base))
        self.app.folder_tree.selection_set(self.app.folder_tree.get_children()[0])
        self.app.on_tree_select()
        self.app.range_start.set('2')
        self.app.range_end.set('3')
        command = self.app.end_entry.bind('<Return>').split('[', 1)[1].split()[0]
        with mock.patch.object(self.app.translation_queue, 'add_number_range',
                               wraps=self.app.translation_queue.add_number_range) as add:
            self.assertEqual(self.root.tk.call(command), 'break')
            add.assert_called_once()
        self.assertEqual([job.path for job in self.app.translation_queue.jobs], paths[1:])
        self.assertEqual(self.app.range_end.get(), '3')
        self.app.manga_busy = True
        self.app.translation_queue.update_controls()
        with mock.patch.object(self.app.translation_queue, 'add_number_range') as add:
            self.assertEqual(self.root.tk.call(command), 'break')
            add.assert_not_called()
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
            deadline = time.monotonic() + 1
            while q.search_after is not None and time.monotonic() < deadline:
                self.root.update()
                time.sleep(.01)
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
        self.assertEqual(q.search_count.get(), '顯示 3 / 3 項')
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
        q.add_paths([self.chapter('Chapter 1'), self.chapter('Chapter 2')])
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
        q.options_menu.invoke(1)  # Turning off export also turns off automatic cleanup.
        self.assertFalse(q.cleanup.get())
        q.jobs = [Job(self.chapter('Chapter 1'), 'cleanup')]
        self.app.komga_path.set('')
        with mock.patch('translation_queue.messagebox.showerror') as error:
            self.assertFalse(q.validate())
        self.assertIn('Komga', error.call_args.args[1])
        for button, window_name in ((q.history_button, 'history_window'), (q.stats_button, 'model_window')):
            button.invoke()
            window = getattr(q, window_name)
            window.withdraw()
            button.invoke()
            self.root.update_idletasks()
            self.assertIs(getattr(q, window_name), window)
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
        self.assertEqual(q.start_button['text'], '開始執行')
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
        self.assertEqual(q.operations_menu.entrycget(7, 'label'), '取消選取')
        self.assertEqual(q.operations_menu.entrycget(7, 'state'), 'normal')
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

    def test_live_usage_is_shown_in_separate_columns(self):
        q = self.app.translation_queue
        self.assertEqual(q.usage_table.set('total', 'tokens'), '尚未回報')
        q.usage_records[0, 'total'] = dict(total_tokens=12345, cost='0.125', requests=4, unpriced_requests=1, missing_usage_requests=1)
        q.show_usage()
        self.assertEqual(q.usage_table.item('total', 'values'), ('合計', '12.35K', 'US$0.13', '4', '僅含已知金額', '用量不完整'))
        q.show_usage()
        self.assertEqual(len(q.usage_table.get_children()), 3)
        self.assertEqual(q.elapsed_label.get(), '00:00:00')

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
        q.retry_count = 7
        pending = q.jobs[:2]
        for job in pending:
            q.pending_file_counts[str(id(job))] = None
            q.count_cache[job.path, job.start_page, job.end_page] = None
        q.update_summary()
        self.assertEqual(q.summary_preview.get().splitlines()[0], '待執行 2 · 完成 1 · 需處理 1')
        self.assertIn('頁數尚未確認', q.summary_preview.get())
        self.assertNotIn('待翻譯 0 頁', q.summary_preview.get())
        self.assertIn('頁數尚未確認', q.summary.get())
        self.assertNotIn('待翻譯 0 頁', q.summary.get())
        self.assertIn('尚未確認', q.selection_page_count(pending))
        self.assertIn('本次重試 7', q.summary.get())
        for job in pending:
            q.pending_file_counts[str(id(job))] = 0
            q.count_cache[job.path, job.start_page, job.end_page] = 0
        q.update_summary()
        self.assertIn('待翻譯 0 頁', q.summary_preview.get())
        self.assertEqual(q.selection_page_count(pending), '0 頁')
        for job, count in zip(pending, (3, 4)):
            q.pending_file_counts[str(id(job))] = count
            q.count_cache[job.path, job.start_page, job.end_page] = count
        q.update_summary()
        self.assertIn('待翻譯 7 頁', q.summary_preview.get())
        with mock.patch('translation_queue.messagebox.showinfo') as info:
            q.view_menu.invoke(2)
        self.assertIn('本次重試 7', info.call_args.args[1])
        self.assertNotIn('｜', info.call_args.args[1])
        for job in pending:
            job.status = 'done'
        q.update_summary()
        self.assertEqual(q.summary_preview.get(), '待執行 0 · 完成 3 · 需處理 1')
        q.jobs[-1].status = 'done'
        q.update_summary()
        self.assertEqual(q.summary_preview.get(), '待執行 0 · 完成 4')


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
        self.assertIn('翻譯頁數：', q.selection_details.get())
        self.assertIn('0 單一｜1 整合', q.selection_details.get())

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
        with mock.patch.object(self.app, "start_export") as export:
            self.app.export_selected()
            export.assert_called_once_with([first, second])
        self.app.folder_tree.selection_set(children[1])
        self.app.folder_tree.item(parent, open=True)
        self.app.apply_scan_data(base, self.app.scan_folder_data(base))
        self.assertEqual(self.app.selected_chapters(), [second])
        parent = self.app.folder_tree.get_children()[0]
        self.assertTrue(self.app.folder_tree.item(parent, "open"))
        self.app.search_text.set("Chapter 1")
        deadline = time.monotonic() + 1
        while self.app.search_after is not None and time.monotonic() < deadline:
            self.root.update()
            time.sleep(.01)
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
        self.assertEqual(self.app.start_entry.get(), '1')
        self.assertEqual(self.app.end_entry.get(), '3')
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
        deadline = time.monotonic() + 5
        while q.running and time.monotonic() < deadline:
            self.root.update()
            time.sleep(.01)
        self.assertFalse(q.running)
        self.assertTrue((self.folder / "Komga/Series/Chapter 1.cbz").is_file())
        self.assertFalse((self.folder / "Komga/Series/Chapter 2.cbz").exists())
        self.assertEqual([j.status for j in q.jobs], ["done", "done"])
        with mock.patch("translation_queue.threading.Thread") as thread:
            q.start()
            thread.assert_not_called()
        self.root.destroy()
        self.root = tk.Tk()
        self.root.withdraw()
        self.app = comic.FileAggregatorApp(self.root)
        restored = self.app.translation_queue
        self.assertEqual([(j.path, j.status) for j in restored.jobs], [(second, "done"), (first, "done")])
        restored.clear_completed()
        self.assertEqual(restored.jobs, [])

    def test_folder_types_stay_distinct_in_scan_selection_queue_and_merge(self):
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
        # Confirmation skips merged inputs but still warns about a same-named output.
        self.app.select_all_chapters(first.parent, base)
        self.assertTrue(self.app.has_explicit_chapter_selection())
        with mock.patch.object(comic.messagebox, 'showwarning') as warning, \
                mock.patch.object(comic.messagebox, 'askyesno', return_value=False) as confirm, \
                mock.patch.object(comic.threading, 'Thread') as worker:
            self.app.confirm_aggregate()
            worker.assert_not_called()
            warning.assert_not_called()
            self.assertIn('已略過 1 個整合資料夾', confirm.call_args.args[1])
            self.assertIn('既有輸出將被取代', confirm.call_args.args[1])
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
        with mock.patch('translation_queue.messagebox.showinfo') as detail:
            q.show_details()
        self.assertNotIn('LLM_CAPACITY', detail.call_args.args[1])
        self.assertNotIn(original, detail.call_args.args[1])
        q.open_history()
        history = q.history_window
        batch = history.tree.get_children()[0]
        history.load_children(batch)
        folder = history.tree.get_children(batch)[0]
        self.assertIn('滿載', history.tree.set(folder, 'error_reason'))
        history.tree.selection_set(folder)
        history.show_details()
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

    def test_ntfy_queue_events_include_final_usage_and_deduplicate(self):
        q = self.app.translation_queue
        q.add_paths([self.chapter('Chapter 1'), self.chapter('Chapter 2')], 'translate')
        with mock.patch.object(q, 'validate', return_value=True), mock.patch('translation_queue.threading.Thread'):
            q.start()
        usage = dict(scope='total', total_tokens=1500, cost='0.011', requests=1, unpriced_requests=0, missing_usage_requests=0)
        with mock.patch.object(q.notifications, 'send') as send:
            for index, status, error in ((0, 'failed', 'Selected model is at capacity'), (1, 'done', '')):
                q.events.put(('usage', index, usage))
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
            self.assertIn('Series / Chapter 1', failure[2])
            self.assertNotIn(str(self.folder), failure[2])
            self.assertIn('1.50K', failure[2])
            self.assertIn('US$0.02', failure[2])
            self.assertIn('完成 1｜異常 0｜失敗 1', total[2])
            self.assertIn('3.00K', total[2])
            self.assertIn('US$0.03', total[2])
            self.assertIn('00:00:30', total[2])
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

        def delayed_publish(*_args):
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
            deadline = time.monotonic() + 3
            while n.pending and time.monotonic() < deadline:
                self.root.update()
                time.sleep(.01)
            self.assertEqual(n.pending, 0)
            self.assertIn('NTFY_CLOUDFLARE_1010', n.status.get())
            self.assertIn('Cloudflare 阻擋用戶端', n.status.get())
            self.assertFalse(self.app.translation_queue.stop.is_set())
            self.assertEqual(str(n.test_button['state']), 'normal')

    def test_merge_enqueues_without_starting_or_requiring_translation_settings(self):
        first, second = self.chapter("Chapter 1"), self.chapter("Chapter 2")
        for chapter, content in ((first, b"first"), (second, b"second")):
            (chapter / "1.png").write_bytes(content)
        base = self.folder / "Comics"
        self.app.base_path.set(str(base))
        self.app.apply_scan_data(base, self.app.scan_folder_data(base))
        self.app.folder_tree.selection_set(self.app.folder_tree.get_children()[0])
        self.app.on_tree_select()
        q = self.app.translation_queue
        q.add_paths([first], "translate")
        q.export.set(True)
        q.cleanup.set(True)
        self.assertEqual((q.installation.get(), self.app.komga_path.get()), ("", ""))
        with mock.patch.object(comic.messagebox, "askyesno", return_value=True) as confirm, \
                mock.patch.object(comic.messagebox, "showerror") as error, \
                mock.patch.object(q, "validate", return_value=False) as validate, \
                mock.patch.object(q, "confirm_cleanup", return_value=False) as cleanup, \
                mock.patch.object(q, "start") as start:
            q.integrate()
            deadline = time.monotonic() + 5
            while self.app.manga_busy and time.monotonic() < deadline:
                self.root.update()
                time.sleep(.01)
            self.assertFalse(self.app.manga_busy)
            confirm.assert_called_once()
            error.assert_not_called()
            validate.assert_not_called()
            cleanup.assert_not_called()
            start.assert_not_called()
        output = first.parent / "Chapter 1-2"
        self.assertEqual([(p.name, p.read_bytes()) for p in sorted(output.iterdir())],
                         [("1.png", b"first"), ("2.png", b"second")])
        self.assertEqual([(j.path, j.status) for j in q.jobs], [(first, "pending"), (output, "pending")])
        self.assertEqual([(j["path"], j["status"]) for j in comic.load_json(self.settings, {})["bt_jobs"]],
                         [(str(first), "pending"), (str(output), "pending")])
        self.assertFalse(q.running)
        self.assertIsNone(q.history_run)
        self.assertFalse(self.app.history_path.exists())
        self.assertEqual(self.app.work_tabs.select(), str(self.app.queue_tab))
        self.assertIn(output, [Path(item[0]) for item in self.app.selected_tree_item()[2]])
        with mock.patch.object(q, "validate", return_value=True) as validate, \
                mock.patch.object(q, "confirm_cleanup", return_value=False) as cleanup, \
                mock.patch("translation_queue.threading.Thread") as worker:
            q.start()
            validate.assert_called_once_with(jobs=q.active_jobs)
            cleanup.assert_called_once_with()
            worker.assert_not_called()

    def test_sort_keeps_manual_merge_range_in_confirmation(self):
        from ui_language import tr
        for number in range(1, 5):
            self.chapter(f"Chapter {number}")
        base = self.folder / "Comics"
        self.app.apply_scan_data(base, self.app.scan_folder_data(base))
        self.app.folder_tree.selection_set(self.app.folder_tree.get_children()[0])
        self.root.update()
        for entry, number in ((self.app.start_entry, "2"), (self.app.end_entry, "3")):
            entry.delete(0, "end")
            entry.insert(0, number)
        self.root.tk.call(self.app.folder_tree.heading("#0", "command"))
        self.root.update()
        self.assertEqual((self.app.start_entry.get(), self.app.end_entry.get()), ("2", "3"))
        with mock.patch.object(comic.messagebox, "askyesno", return_value=False) as confirm:
            self.app.confirm_aggregate()
        message = confirm.call_args.args[1]
        for number in (2, 3):
            self.assertIn(f"Chapter {number}", message)
        for number in (1, 4):
            self.assertNotIn(f"Chapter {number}", message)

    def test_merge_confirmation_skips_merged_within_original_range_and_cleanup(self):
        folders = [self.chapter(name) for name in ('Chapter 1', 'Chapter 1-4', 'Chapter 2', 'Chapter 3', 'Chapter 9')]
        for folder in folders:
            (folder / '1.png').write_bytes(folder.name.encode())
        base = self.folder / 'Comics'
        self.app.apply_scan_data(base, self.app.scan_folder_data(base))
        self.app.folder_tree.selection_set(self.app.folder_tree.get_children()[0])
        self.app.on_tree_select()
        for entry, value in ((self.app.start_entry, '2'), (self.app.end_entry, '4')):
            entry.delete(0, 'end')
            entry.insert(0, value)
        self.app.remove_sources_after_aggregate.set(True)
        self.app.keep_last_source.set(False)
        for enqueue in (False, True):
            with mock.patch.object(comic.messagebox, 'askyesno', return_value=True) as confirm, \
                    mock.patch.object(comic.threading, 'Thread') as worker:
                self.app.confirm_aggregate(translate_after=enqueue)
                args = worker.call_args.kwargs['args']
                self.assertEqual([item[1] for item in args[0]], ['Chapter 2', 'Chapter 3'])
                self.assertEqual(args[1:], (0, 1, True, False))
                self.assertIn('已略過 1 個整合資料夾', confirm.call_args.args[1])
                self.assertEqual(self.app.translate_after, enqueue)
            self.app.set_manga_busy(False)
        self.app.aggregate_worker(*args)
        output = folders[0].parent / 'Chapter 2-3'
        self.assertEqual([(output / f'{i}.png').read_bytes() for i in (1, 2)], [b'Chapter 2', b'Chapter 3'])
        self.assertTrue((folders[1] / 'result/1.png').exists())
        self.assertTrue(folders[0].exists())
        self.assertTrue(folders[4].exists())
        self.assertFalse(folders[2].exists())
        self.assertFalse(folders[3].exists())
        self.app.select_all_chapters(folders[0].parent, base, 'merged')
        with mock.patch.object(comic.messagebox, 'showinfo') as info, \
                mock.patch.object(comic.messagebox, 'askyesno') as confirm, \
                mock.patch.object(comic.threading, 'Thread') as worker:
            self.app.confirm_aggregate(translate_after=True)
            self.assertIn('沒有可整合的單一章節', info.call_args.args[1])
            confirm.assert_not_called()
            worker.assert_not_called()
            self.assertFalse(self.app.manga_busy)

    def test_keep_last_source_is_independent_persisted_and_used_in_confirmation(self):
        self.assertFalse(self.app.remove_sources_after_aggregate.get())
        self.assertTrue(self.app.keep_last_source.get())
        self.app.keep_last_source_checkbox.invoke()
        self.assertFalse(self.app.remove_sources_after_aggregate.get())
        self.app.remove_sources_checkbox.invoke()
        saved = comic.load_json(self.settings, {})
        self.assertIs(saved['remove_sources_after_aggregate'], True)
        self.assertIs(saved['keep_last_source'], False)
        for number in (1, 2):
            self.chapter(f"Chapter {number}")
        base = self.folder / "Comics"
        self.app.apply_scan_data(base, self.app.scan_folder_data(base))
        self.app.folder_tree.selection_set(self.app.folder_tree.get_children()[0])
        self.root.update()
        with mock.patch.object(comic.messagebox, "askyesno", return_value=True) as confirm, \
                mock.patch.object(comic.threading, "Thread") as thread:
            self.app.confirm_aggregate()
        self.assertIn("所有來源資料夾", confirm.call_args.args[1])
        self.assertIn("整合輸出除外", confirm.call_args.args[1])
        self.assertEqual(thread.call_args.kwargs['args'][-2:], (True, False))
        self.assertTrue(self.app.keep_last_source_checkbox.instate(['disabled']))
        self.app.set_manga_busy(False)
        self.app.keep_last_source.set(True)
        with mock.patch.object(comic.messagebox, "askyesno", return_value=False) as confirm:
            self.app.confirm_aggregate()
        self.assertIn("保留：Chapter 2", confirm.call_args.args[1])
        for handle in self.root.tk.call("after", "info"):
            self.root.tk.call("after", "cancel", handle)
        self.root.destroy()
        self.root = tk.Tk()
        self.root.withdraw()
        self.app = comic.FileAggregatorApp(self.root)
        self.assertTrue(self.app.remove_sources_after_aggregate.get())
        self.assertFalse(self.app.keep_last_source.get())

    def test_series_sort_settings_preserve_chapters_selection_and_survive_restart(self):
        from ui_language import tr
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
                    self.assertEqual((self.app.start_entry.get(), self.app.end_entry.get()), ("2", "2"))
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
        self.root = tk.Tk()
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
            deadline = time.monotonic() + 5
            while self.app.manga_busy and time.monotonic() < deadline:
                self.root.update()
                time.sleep(.01)
            self.assertFalse(self.app.manga_busy)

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
                mock.patch.object(comic.messagebox, "showerror") as error:
            self.app.folder_context_menu.invoke(0)
            wait_for_idle()
            error.assert_not_called()
        self.assertFalse(second.exists())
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

    def test_double_click_adds_only_clicked_chapter_with_selected_action_and_deduplicates(self):
        from comic_core import load_json
        from ui_language import tr
        first, second = self.chapter("Chapter 1"), self.chapter("Chapter 2")
        base = self.folder / "Comics"
        self.app.apply_scan_data(base, self.app.scan_folder_data(base))
        tree, q = self.app.folder_tree, self.app.translation_queue
        parent = tree.get_children()[0]
        tree.item(parent, open=True)
        children = tree.get_children(parent)
        tree.selection_set(*children)
        self.app.work_tabs.select(self.app.export_tab)
        self.root.deiconify()
        self.root.update()
        q.action.set(tr("匯出"))
        x, y, _, height = tree.bbox(children[1])
        self.double_click(x + 80, y + height // 2, 10000)
        self.assertEqual([(j.path, j.action) for j in q.jobs], [(second, "export")])
        self.assertEqual(self.app.work_tabs.select(), str(self.app.queue_tab))
        self.double_click(x + 80, y + height // 2, 11000)
        self.assertEqual(len(q.jobs), 1)
        saved = load_json(self.settings, {})["bt_jobs"]
        self.assertEqual([(r["path"], r["action"]) for r in saved], [(str(second), "export")])
        q.action.set(tr("翻譯"))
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

    def test_page_range_edits_only_one_job_and_survives_restart(self):
        from comic_core import load_json
        from ui_language import tr
        first, second = self.chapter("Chapter 1"), self.chapter("Chapter 2")
        for chapter in (first, second):
            for index in range(1, 6):
                (chapter / f"{index}.png").touch()
        q = self.app.translation_queue
        q.add_paths([first, second], "translate")
        self.wait_counts(q)
        self.assertIn("待翻譯 10 頁", q.summary.get())
        q.jobs[0].status = "done"
        q.tree.selection_set(str(id(q.jobs[0])))
        dialog = q.edit_page_range()
        box = dialog.winfo_children()[0]
        first_input, last_input = (box.grid_slaves(row=row, column=1)[0] for row in (2, 3))
        self.assertEqual((first_input.get(), last_input.get()), ("1", ""))
        export_check = box.grid_slaves(row=4)[0]
        self.assertFalse(export_check.instate(["selected"]))
        self.assertTrue(export_check.instate(["disabled"]))
        first_input.set("2")
        last_input.set("4")
        self.assertFalse(export_check.instate(["disabled"]))
        export_check.invoke()
        buttons = box.grid_slaves(row=6)[0].winfo_children()
        next(b for b in buttons if b["text"] == tr("套用")).invoke()
        self.assertEqual((q.jobs[0].start_page, q.jobs[0].end_page, q.jobs[0].status), (2, 4, "pending"))
        self.assertEqual((q.jobs[1].start_page, q.jobs[1].end_page), (1, None))
        self.wait_counts(q)
        self.assertIn("待翻譯 8 頁", q.summary.get())
        self.assertEqual([j.range_export for j in q.jobs], [True, False])
        self.assertIn("2", q.tree.set(str(id(q.jobs[0])), "pages"))
        self.assertEqual(load_json(self.settings, {})["bt_jobs"][0]["end_page"], 4)
        another = tk.Toplevel(self.root)
        restored = comic.FileAggregatorApp(another).translation_queue
        self.wait_counts(restored)
        self.assertIn("待翻譯 8 頁", restored.summary.get())
        self.assertEqual([(j.start_page, j.end_page) for j in restored.jobs], [(2, 4), (1, None)])
        self.assertEqual([j.range_export for j in restored.jobs], [True, False])
        another.destroy()
        q.jobs[0].status = "done"
        dialog = q.edit_page_range()
        box = dialog.winfo_children()[0]
        self.assertTrue(box.grid_slaves(row=4)[0].instate(["selected"]))
        box.grid_slaves(row=4)[0].invoke()
        buttons = box.grid_slaves(row=6)[0].winfo_children()
        next(b for b in buttons if b["text"] == tr("套用")).invoke()
        self.assertFalse(q.jobs[0].range_export)
        self.assertEqual(q.jobs[0].status, "pending")
        dialog = q.edit_page_range()
        buttons = dialog.winfo_children()[0].grid_slaves(row=6)[0].winfo_children()
        next(b for b in buttons if b["text"] == tr("全部頁面")).invoke()
        next(b for b in buttons if b["text"] == tr("套用")).invoke()
        self.assertEqual((q.jobs[0].start_page, q.jobs[0].end_page), (1, None))
        self.assertFalse(q.jobs[0].range_export)
        self.wait_counts(q)
        self.assertIn("待翻譯 10 頁", q.summary.get())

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

    def test_range_export_controls_output_validation_and_legacy_jobs_default_off(self):
        from comic_core import save_json
        chapter = self.chapter("Chapter 1")
        (chapter / "1.png").touch()
        save_json(self.settings, {"bt_export": True, "bt_jobs": [dict(
            path=str(chapter), action="translate", start_page=1, end_page=1)]})
        another = tk.Toplevel(self.root)
        q = comic.FileAggregatorApp(another).translation_queue
        self.assertFalse(q.jobs[0].range_export)
        with mock.patch.object(q, "command"), mock.patch("translation_queue.messagebox.showerror") as error:
            self.assertTrue(q.validate())  # Global export does not require an output for this range.
            q.app.komga_path.set(str(chapter))
            self.assertTrue(q.validate())
            error.assert_not_called()
            q.jobs[0].range_export = True
            self.assertTrue(q.validate())  # The worker rejects this job, without blocking other paths.
            q.export.set(False)
            q.app.komga_path.set("")
            self.assertFalse(q.validate())  # Per-job opt-in requires an output even when global export is off.
            q.app.komga_path.set(str(self.folder / "Komga"))
            self.assertTrue(q.validate())
            q.app.komga_path.set("")
            q.jobs.append(Job(chapter, "export"))
            q.jobs[0].range_export = False
            self.assertFalse(q.validate())  # A separate manual export keeps its own requirements.
        another.destroy()

    def test_page_range_rejects_multi_selection_nontranslation_busy_and_bad_values(self):
        from ui_language import tr
        chapter = self.chapter("Chapter 1")
        (chapter / "1.png").touch()
        q = self.app.translation_queue
        q.add_paths([chapter], "translate")
        q.add_paths([chapter], "export")
        selections = ((), tuple(str(id(j)) for j in q.jobs), (str(id(q.jobs[1])),))
        for selection in selections:
            q.tree.selection_set(*selection)
            q.update_controls()
            self.assertEqual(q.action_states["翻譯頁數"], "disabled")
            self.assertIsNone(q.edit_page_range())
        q.tree.selection_set(str(id(q.jobs[0])))
        self.app.set_manga_busy(True)
        self.assertIsNone(q.edit_page_range())
        self.app.set_manga_busy(False)
        q.update_controls()
        self.assertEqual(q.action_states["翻譯頁數"], "normal")
        dialog = q.edit_page_range()
        box = dialog.winfo_children()[0]
        box.grid_slaves(row=2, column=1)[0].set("0")
        buttons = box.grid_slaves(row=6)[0].winfo_children()
        with mock.patch("translation_queue.messagebox.showerror") as error:
            next(b for b in buttons if b["text"] == tr("套用")).invoke()
        error.assert_called_once()
        self.assertEqual(q.jobs[0].start_page, 1)
        self.assertTrue(dialog.winfo_exists())
        dialog.destroy()

    def test_translation_completion_opens_final_location_once(self):
        from queue_worker import run_jobs
        chapter = self.chapter("Chapter 1, 測試")
        (chapter / "1.png").write_bytes(b"source")
        q = self.app.translation_queue
        self.assertFalse(q.open_after_completion.get())
        for opening, exporting in ((False, False), (False, True), (True, False), (True, True)):
            q.open_after_completion.set(opening)
            with self.subTest(opening=opening, exporting=exporting), \
                    mock.patch("queue_worker.translator_command", return_value=([], self.folder, None)), \
                    mock.patch("queue_worker.run_translation"), \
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
            index = next(i for i in range(q.options_menu.index("end") + 1)
                         if q.options_menu.entrycget(i, "label") == "完成後開啟資料夾")
            q.options_menu.invoke(index)
            self.assertIs(comic.load_json(self.settings, {})["bt_open_after_completion"], expected)
            self.app.set_manga_busy(True)
            self.assertTrue(q.options_menu.master.instate(["disabled"]))
            self.app.set_manga_busy(False)
            self.root.update_idletasks()
            for handle in self.root.tk.call("after", "info"):
                self.root.tk.call("after", "cancel", handle)
            self.root.destroy()
            self.root = tk.Tk()
            self.root.withdraw()
            self.app = comic.FileAggregatorApp(self.root)
            self.assertIs(self.app.translation_queue.open_after_completion.get(), expected)

    def test_manual_export_open_failure_releases_busy_state(self):
        self.app.set_manga_busy(True)
        self.app.open_after_export.set(True)
        counts = dict(created=1, updated=0, skipped=0, failed=0)
        self.app.events.put(('done', counts, [], str(self.folder), None))
        with mock.patch.object(comic.os, 'startfile', side_effect=OSError('Explorer unavailable')), \
                mock.patch.object(comic.messagebox, 'showinfo'), \
                mock.patch.object(comic.messagebox, 'showwarning') as warning:
            self.app.poll_events()
        self.assertFalse(self.app.manga_busy)
        warning.assert_called_once()
        self.assertIn(str(self.folder), warning.call_args.args[1])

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
        from ui_language import tr
        chapter = self.chapter("Chapter 1")
        (chapter / "1.png").write_bytes(b"source")
        q = self.app.translation_queue
        q.add_paths([chapter], "translate")
        q.active_jobs = tuple(q.jobs)
        diagnostic = "[ERROR  ] trans_llm:_translate:1385 - LLM translation failed: unexpected keyword"
        with mock.patch("queue_worker.translator_command", return_value=([], self.folder, None)), \
                mock.patch("queue_worker.run_translation", return_value=diagnostic), \
                mock.patch("queue_worker.export_chapter") as export, \
                mock.patch("queue_worker.clear_work_folders") as cleanup, \
                mock.patch("translation_queue.os.startfile"):
            run_jobs(q.active_jobs, dict(bt_path="installed", bt_config="", bt_export=True, bt_cleanup=True),
                     str(self.folder / "Komga"), True, q.stop, q.events.put)
            q.poll()
        export.assert_not_called()
        cleanup.assert_not_called()
        self.assertEqual(q.jobs[0].status, "done_warning")
        self.assertIn(tr("翻譯過程出現錯誤，略過自動匯出與清理；請檢查結果後再手動匯出"), q.jobs[0].error)

    def test_completed_anomaly_is_visible_persisted_and_can_be_retried(self):
        from comic_core import load_json
        from queue_worker import run_jobs
        from ui_language import tr
        chapter = self.chapter("Chapter 1")
        (chapter / "1.png").write_bytes(b"source")
        q = self.app.translation_queue
        q.add_paths([chapter], "translate")
        q.active_jobs = tuple(q.jobs)
        with mock.patch("queue_worker.translator_command", return_value=([], self.folder, None)), \
                mock.patch("queue_worker.run_translation", return_value="exit=3221225477"), \
                mock.patch("translation_queue.os.startfile"):
            run_jobs(q.active_jobs, dict(bt_path="installed", bt_config=""), "", True, q.stop, q.events.put)
            q.poll()
        self.assertEqual(q.jobs[0].status, "done_warning")
        self.assertEqual(q.tree.set(str(id(q.jobs[0])), "status"), tr("完成需檢查"))
        self.assertIn("3221225477", q.jobs[0].error)
        self.assertEqual(load_json(self.settings, {})["bt_jobs"][0]["status"], "done_warning")
        q.tree.selection_set(str(id(q.jobs[0])))
        q.retry()
        self.assertEqual((q.jobs[0].status, q.jobs[0].error), ("pending", ""))

    def test_statistics_overview_and_progress_times_fit_each_language(self):
        import json
        from ui_language import tr
        from queue_history import MODEL_COLUMNS
        for language in ('zh-TW', 'en', 'ja'):
            with self.subTest(language=language):
                case = WorkflowTests()
                with mock.patch.object(comic, 'load_json', return_value={'ui_language': language}):
                    case.setUp()
                try:
                    root, q = case.root, case.app.translation_queue
                    root.deiconify()
                    q.usage_records[0, 'OCR'] = dict(model='demo', total_tokens=12345, prompt=12000,
                                                    requests=2, cost='0.000021', missing_usage_requests=0,
                                                    unpriced_requests=0)
                    q.open_model_stats()
                    root.update()
                    table = q.model_usage_table
                    overview = ('scope', 'model', 'total_tokens', 'requests', 'cost')
                    self.assertEqual(table['displaycolumns'], overview)
                    self.assertLessEqual(sum(table.column(key, 'width') for key in overview), table.winfo_width())
                    row = json.dumps(['OCR', 'demo'])
                    table.selection_set(row)
                    values = table.item(row, 'values')
                    table.column_toggle.invoke()
                    self.assertEqual(table['displaycolumns'], tuple(MODEL_COLUMNS))
                    table.xview_moveto(1)
                    table.column_toggle.invoke()
                    self.assertEqual(table.item(row, 'values'), values)
                    self.assertEqual(table.selection(), (row,))
                    self.assertEqual(table.xview()[0], 0)
                    self.assertEqual(q.usage_table.set('OCR', 'cost'), 'US$0.000021')
                    q.toggle_progress()
                    popup = q.bt_bars['OCR'].winfo_toplevel()
                    popup.geometry('760x340')
                    for name, eta in zip(q.bt_bars, ('12:34', '25:01:01', None, '00:00')):
                        q.bt_progress[name] = (10, 1234, 12340, eta, True)
                        q.bt_elapsed[name] = 100
                        q.time_labels[name].set(tr('累計耗時：{0}').format('25:01:01'))
                        q.show_bt_progress(name)
                    root.update()
                    self.assertIn('00:12:34', q.bt_labels['Text Detection'].get())
                    self.assertIn('25:01:01', q.bt_labels['OCR'].get())
                    self.assertIn(tr('估算中'), q.bt_labels['Inpaint'].get())
                    self.assertIn('1,234/12,340', q.bt_labels['Translation'].get())
                    q.show_bt_progress('Translation', '失敗')
                    self.assertIn(tr('{0}%｜{1}/{2} 頁｜狀態 {3}').format(10, '1,234', '12,340', tr('失敗')),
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
        self.assertTrue(q.view_button.winfo_ismapped())


    def test_main_actions_fit_small_windows_in_each_language(self):
        for language in ('zh-TW', 'en', 'ja'):
            with self.subTest(language=language):
                case = WorkflowTests()
                with mock.patch.object(comic, 'load_json', return_value={'ui_language': language}):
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
                    widgets = (app.library_menu, app.manga_choice, q.action_choice, app.start_entry, app.end_entry, app.add_range_button,
                               app.add_selected_button, q.start_button, q.pause_button, q.stop_button,
                               q.operations_button, q.view_button, q.workflow_choice,
                               q.history_button, q.stats_button, q.progress_button)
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
                    for index in range(5):
                        q.workflow_menu.invoke(index)
                        root.update()
                        for widget in (q.workflow_choice, q.start_button, q.pause_button, q.stop_button):
                            self.assertTrue(widget.winfo_ismapped())
                            self.assertGreaterEqual(widget.winfo_width(), widget.winfo_reqwidth())
                            self.assertLessEqual(widget.winfo_rootx() + widget.winfo_width(),
                                                 root.winfo_rootx() + root.winfo_width())
                    app.panes.sashpos(0, 180)
                    root.update()
                    self.assertTrue(app.add_selected_button.winfo_ismapped())
                    app.panes.sashpos(0, 430)
                    root.update()
                    for widget in (app.manga_choice, app.start_entry, app.end_entry, app.add_range_button, q.action_choice,
                                   q.view_button):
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

    def test_library_export_and_cleanup_wait_for_the_queue(self):
        q = self.app.translation_queue
        q.running = True
        q.update_controls()
        buttons = (self.app.export_selected_button, self.app.export_all_button, self.app.cleanup_button)
        self.assertEqual([str(b.cget('state')) for b in buttons], ['disabled'] * 3)
        with mock.patch.object(self.app, 'set_manga_busy') as busy,                 mock.patch.object(comic.messagebox, 'askyesno') as ask:
            self.app.start_export([Path('x')])
            self.app.confirm_cleanup()
        busy.assert_not_called()
        ask.assert_not_called()
        q.running = False
        q.update_controls()
        self.assertEqual([str(b.cget('state')) for b in buttons], ['normal'] * 3)

    def test_layout_fits_standard_desktop(self):
        self.root.geometry('1024x780')
        self.root.deiconify()
        self.app.work_tabs.select(self.app.queue_tab)
        self.root.update()
        self.root.update_idletasks()
        footer = self.app.translation_queue.view_button
        self.assertTrue(footer.winfo_ismapped())
        self.assertLessEqual(footer.winfo_rooty() - self.root.winfo_rooty() + footer.winfo_reqheight(), 780)
        self.assertEqual(len(self.app.work_tabs.tabs()), 4)
        n = self.app.translation_queue.notifications
        self.app.work_tabs.select(n.tab)
        self.root.update()
        self.assertTrue(n.test_button.winfo_ismapped())
        self.assertLessEqual(n.test_button.winfo_rooty() - self.root.winfo_rooty() + n.test_button.winfo_height(), 780)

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
        clock, callbacks, handles = [100.0], {}, iter(range(10000))
        def schedule(_delay, callback):
            handle = str(next(handles))
            callbacks[handle] = callback
            return handle
        def advance(seconds):
            clock[0] += seconds
            callback = callbacks.pop(q.sash_after)
            callback()
            self.root.update()
        with mock.patch('translation_queue.time.monotonic', side_effect=lambda: clock[0]), \
                mock.patch.object(self.root, 'after', side_effect=schedule), \
                mock.patch.object(self.root, 'after_cancel', side_effect=lambda handle: callbacks.pop(handle, None)):
            q.animate_sash(0)
            advance(.06)
            before = panes.sashpos(0)
            q.animate_sash(300)
            advance(.005)
            self.assertLess(panes.sashpos(0), before, 'reversal must decelerate existing motion first')
            ratio = 300 / panes.winfo_width()
            self.root.geometry('900x700')
            self.root.update()
            for _ in range(100):
                if q.sash_after is None:
                    break
                advance(.016)
            self.assertIsNone(q.sash_after)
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
        clock, callbacks, handles = [100.0], {}, iter(range(10000))
        def schedule(_delay, callback):
            handle = str(next(handles))
            callbacks[handle] = callback
            return handle
        with mock.patch.object(q.tree, 'column', wraps=q.tree.column) as columns, \
                mock.patch('translation_queue.time.monotonic', side_effect=lambda: clock[0]), \
                mock.patch.object(self.root, 'after', side_effect=schedule):
            q.toggle_queue_size()
            clock[0] += .06
            callbacks.pop(q.sash_after)()
            self.root.update()
            self.assertIsNotNone(q.sash_after)
            self.assertFalse(any('width' in call.kwargs for call in columns.call_args_list))
            self.assertEqual(self.app.folder_details_label.winfo_reqheight(), height)
            for _ in range(100):
                if q.sash_after is None:
                    break
                clock[0] += .016
                callbacks.pop(q.sash_after)()
                self.root.update()
            self.assertIsNone(q.sash_after)
            self.assertTrue(any('width' in call.kwargs for call in columns.call_args_list))

    def test_queue_can_expand_restore_and_resize_with_progress_open(self):
        self.root.geometry('1024x780')
        self.root.deiconify()
        self.root.update()
        q, panes = self.app.translation_queue, self.app.panes
        panes.sashpos(0, 300)
        self.root.update()
        before = q.tree.winfo_width()
        ratio = panes.sashpos(0) / panes.winfo_width()
        def finish_animation():
            deadline = time.monotonic() + 1
            while q.sash_after is not None and time.monotonic() < deadline:
                self.root.update()
                time.sleep(.01)
            self.assertIsNone(q.sash_after)
        q.toggle_queue_size()
        self.assertIsNotNone(q.sash_after)
        finish_animation()
        self.assertEqual(panes.sashpos(0), 0)
        self.assertGreater(q.tree.winfo_width(), before)
        for toggle in (q.toggle_progress, q.toggle_usage):
            toggle()
            self.root.update()
            self.assertEqual(panes.sashpos(0), 0)
            self.assertTrue(q.tree.winfo_ismapped())
            toggle()
        self.root.geometry('900x700')
        self.root.update()
        self.assertEqual(panes.sashpos(0), 0)
        q.toggle_queue_size()
        finish_animation()
        self.assertAlmostEqual(panes.sashpos(0) / panes.winfo_width(), ratio, delta=.01)
        # Rapid reversal resumes from the current frame and restores the same ratio.
        q.toggle_queue_size()
        self.root.update()
        q.toggle_queue_size()
        finish_animation()
        self.assertAlmostEqual(panes.sashpos(0) / panes.winfo_width(), ratio, delta=.01)
        panes.sashpos(0, 200)
        self.root.update()
        self.assertEqual(panes.sashpos(0), 200)
        q.toggle_queue_size()
        handle = q.sash_after
        self.assertIsNotNone(handle)
        panes.event_generate('<ButtonPress-1>', x=panes.sashpos(0), y=10)
        panes.event_generate('<ButtonRelease-1>', x=panes.sashpos(0), y=10)
        self.assertIsNone(q.sash_after)
        self.assertIsNone(q.queue_restore_ratio)
        self.assertEqual(q.sash_velocity, 0)
        self.assertNotIn(handle, self.root.tk.call('after', 'info'))
        panes.sashpos(0, 200)
        self.root.update()
        self.assertEqual(panes.sashpos(0), 200)
        q.toggle_queue_size()
        handle = q.sash_after
        with mock.patch.object(self.app, 'save_settings', return_value=True), \
                mock.patch.object(self.root, 'destroy') as destroy:
            self.app.close()
            destroy.assert_called_once()
        self.assertIsNone(q.sash_after)
        self.assertNotIn(handle, self.root.tk.call('after', 'info'))


    def test_queue_details_preserve_library_and_queue_space(self):
        self.root.geometry('980x720')
        self.root.deiconify()
        self.root.update()
        q, panes = self.app.translation_queue, self.app.panes
        panes.sashpos(0, 335)
        self.root.update()
        initial = (panes.sashpos(0), q.tree.winfo_width(), q.tree.winfo_height())
        for _ in range(2):
            q.progress_button.invoke()
            q.view_menu.invoke(0)
            self.root.update()
            self.assertTrue(q.bt_bars['OCR'].master.winfo_ismapped())
            self.assertTrue(q.usage_table.master.winfo_ismapped())
            self.assertTrue(self.app.add_range_button.winfo_ismapped())
            self.assertEqual((panes.sashpos(0), q.tree.winfo_width(), q.tree.winfo_height()), initial)
            q.toggle_progress()
            q.toggle_usage()
            self.root.update()
            self.assertEqual((panes.sashpos(0), q.tree.winfo_width(), q.tree.winfo_height()), initial)
        q.history_button.invoke()
        self.root.update()
        self.assertTrue(q.history_window.winfo_exists())
        self.assertTrue(q.stats_button.winfo_ismapped())


    def test_queue_sections_collapse_independently_and_keep_receiving_updates(self):
        from queue_worker import parse_bt_usage
        from test_bt_usage import usage_line
        q = self.app.translation_queue
        self.root.geometry('980x720')
        self.root.deiconify()
        self.root.update()
        # Reserve queue space so expanded content is visible on small CI desktops.
        self.app.panes.sashpos(0, 120)
        self.root.update()
        progress_grid = q.bt_bars['OCR'].master
        usage_grid = q.usage_table.master
        self.assertFalse(progress_grid.winfo_ismapped())
        self.assertFalse(usage_grid.winfo_ismapped())
        q.toggle_progress()
        q.toggle_usage()
        self.root.update()
        self.assertTrue(progress_grid.winfo_ismapped())
        self.assertTrue(usage_grid.winfo_ismapped())
        self.assertTrue(q.tree.winfo_ismapped())
        expanded_height = q.tree.winfo_height()
        self.app.set_manga_busy(True)
        q.running, q.started_at = True, 100
        self.assertFalse(q.progress_button.instate(['disabled']))
        self.assertFalse(q.view_button.instate(['disabled']))
        q.toggle_progress()
        self.root.update()
        self.assertFalse(progress_grid.winfo_ismapped())
        self.assertTrue(usage_grid.winfo_ismapped())
        self.assertEqual(q.tree.winfo_height(), expanded_height)
        q.toggle_usage()
        self.root.update_idletasks()
        self.assertFalse(usage_grid.winfo_ismapped())
        self.assertTrue(q.view_button.winfo_ismapped())
        for event in [('bt_progress', 'OCR', 50, 24, 48, '01:00'),
                      ('stage_time', 0, 'OCR', 60),
                      ('usage', 0, parse_bt_usage(usage_line())),
                      ('stage', '匯出', 10), ('done',)]:
            q.events.put(event)
        with mock.patch('translation_queue.time.monotonic', return_value=220):
            q.poll()
        q.toggle_progress()
        q.toggle_usage()
        self.root.update_idletasks()
        self.assertTrue(progress_grid.winfo_ismapped())
        self.assertTrue(usage_grid.winfo_ismapped())
        self.assertEqual(q.bt_bars['OCR']['value'], 50)
        self.assertIn('24/48', q.bt_labels['OCR'].get())
        self.assertIn('00:01:00', q.time_labels['OCR'].get())
        self.assertIn('1.27M', q.usage_labels['total'].get())
        self.assertIn('US$2.49', q.usage_labels['total'].get())
        self.assertIn('00:02:00', q.elapsed_label.get())
        self.assertTrue(q.stage.winfo_ismapped())

    def test_window_size_survives_close_and_sections_restart_collapsed(self):
        self.root.geometry('900x700')
        self.root.deiconify()
        self.root.update()
        q = self.app.translation_queue
        q.toggle_progress()
        q.toggle_usage()
        self.root.update()
        self.app.close()
        saved = comic.load_json(self.settings, {})
        self.assertEqual(saved['window_size'], [900, 700])
        self.assertIs(saved['window_maximized'], False)
        self.root = tk.Tk()
        self.app = comic.FileAggregatorApp(self.root)
        self.root.update()
        self.assertEqual((self.root.winfo_width(), self.root.winfo_height()), (900, 700))
        q = self.app.translation_queue
        self.assertFalse(q.bt_bars['OCR'].master.winfo_ismapped())
        self.assertFalse(q.usage_table.master.winfo_ismapped())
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
        index = next(i for i in range(q.view_menu.index('end') + 1)
                     if q.view_menu.type(i) == 'command' and q.view_menu.entrycget(i, 'label') == '佇列摘要')
        with mock.patch.object(translation_queue.messagebox, 'showinfo') as info:
            q.view_menu.invoke(index)
        self.assertEqual(info.call_args.args[1].splitlines()[0], '佇列 1 項')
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
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline and (self.app.manga_busy or not self.app.folder_tree.get_children()):
                    self.root.update()
                    time.sleep(.02)
                q = self.app.translation_queue
                q.add_paths([self.folder / 'lib' / 'Alpha' / 'Chapter 1', self.folder / 'lib' / 'Beta' / 'Chapter 2'], 'translate')
                for series in self.app.folder_tree.get_children():
                    self.app.folder_tree.item(series, open=True)
                    self.app.load_series_children(series)
                windows = [self.root]
                for opener in (self.app.open_aggregate, q.open_history, q.open_model_stats, q.open_jev_stats, q.scheduler.show,
                               lambda: translation_queue.open_pricing(self.root, q.token_rates, self.app.save_settings)):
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
        self.root = tk.Tk()
        self.app = comic.FileAggregatorApp(self.root)
        self.root.update()
        self.assertEqual(self.root.state(), 'zoomed')
        self.root.state('normal')
        self.root.update()
        self.assertEqual((self.root.winfo_width(), self.root.winfo_height()), (900, 700))

    def test_usage_totals_do_not_double_count_scopes_or_repeated_summaries(self):
        from queue_worker import parse_bt_usage
        from test_bt_usage import usage_line
        q = self.app.translation_queue
        records = [parse_bt_usage(usage_line(scope, tokens, cost)) for scope, tokens, cost in
                   [('OCR ', 503029, '0.971684'), ('translation ', 771156, '1.511601'), ('', 1274185, '2.483284')]]
        for record in records + [records[-1]]:
            q.events.put(('usage', 0, record))
        q.poll()
        self.assertIn('503.03K', q.usage_labels['OCR'].get())
        self.assertIn('US$0.98', q.usage_labels['OCR'].get())
        self.assertIn('771.16K', q.usage_labels['translation'].get())
        self.assertIn('US$1.52', q.usage_labels['translation'].get())
        self.assertIn('1.27M', q.usage_labels['total'].get())
        self.assertIn('US$2.49', q.usage_labels['total'].get())
        q.events.put(('usage', 1, records[-1]))
        q.poll()
        self.assertIn('2.55M', q.usage_labels['total'].get())
        self.assertIn('US$4.97', q.usage_labels['total'].get())
        q.events.put(('usage', 1, parse_bt_usage(usage_line(cost='unavailable'))))
        q.poll()
        self.assertIn('US$2.49', q.usage_labels['total'].get())
        self.assertIn('僅含已知金額', q.usage_labels['total'].get())

    def test_history_columns_fit_without_horizontal_scrolling(self):
        self.app.translation_queue.open_history()
        window = self.app.translation_queue.history_window
        for width in (820, 1500, 1120, 820):
            window.geometry(f"{width}x700")
            self.root.update()
            columns = window.tree['displaycolumns']
            self.assertTrue({'status', 'tokens', 'cost', 'requests'}.issubset(columns))
            total = sum(window.tree.column(key, 'width') for key in ('#0', *columns))
            self.assertLessEqual(total, window.tree.winfo_width())
            self.assertEqual(window.tree.xview(), (0.0, 1.0))
            if width == 1500:
                self.assertIn('end', columns)

    def test_history_grand_totals_stay_at_bottom_and_ignore_filters_and_selection(self):
        from queue_history import save_run
        usage = dict(total_tokens=1000, requests=1, cost='0.004', missing_usage_requests=0, unpriced_requests=0)
        for index in range(2):
            record = dict(id=f'run-{index}', started_at=f'2026-09-1{index + 3}', saved_at='2026-09-15',
                          status='done', elapsed_seconds=3600, jobs=[dict(
                              path=f'Chapter {index}', action='export', status='done', usage={'total': usage})])
            save_run(self.app.history_path, record)
        self.app.translation_queue.open_history()
        window = self.app.translation_queue.history_window
        self.root.update()
        expected = [window.totals.item(row, 'values') for row in window.totals.get_children()]
        self.assertEqual({key: var.get() for key, var in window.total_counts.items()}, {'runs': '2', 'jobs': '2', 'elapsed': '02:00:00'})
        self.assertEqual(window.totals.item('total', 'values'), ('合計', '2.00K', 'US$0.008000', '2', '完整', '完整'))
        window.tree.selection_set('run-0')
        window.show_details()
        self.assertEqual([window.totals.item(row, 'values') for row in window.totals.get_children()], expected)
        window.keyword.set('Chapter 0')
        window.start.set('2026-09-13')
        window.end.set('2026-09-13')
        window.refresh()
        self.assertEqual(len(window.tree.get_children()), 1)
        self.assertEqual([window.totals.item(row, 'values') for row in window.totals.get_children()], expected)
        window.keyword.set('no matching folder')
        window.refresh()
        self.assertEqual(window.tree.get_children(), ())
        self.assertEqual([window.totals.item(row, 'values') for row in window.totals.get_children()], expected)
        window.geometry('820x480')
        self.root.update()
        self.assertGreater(window.totals.winfo_rooty(), window.details.winfo_rooty())
        self.assertLessEqual(window.totals.winfo_rooty() + window.totals.winfo_height(),
                             window.winfo_rooty() + window.winfo_height())
        record.update(id='run-2')
        save_run(self.app.history_path, record)
        window.refresh()
        self.assertEqual(window.total_counts['runs'].get(), '3')
        self.assertEqual(window.totals.set('total', 'cost'), 'US$0.02')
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

    def test_queue_totals_match_collapsed_history_and_folder_breakdown(self):
        from queue_history import find_runs
        from queue_worker import parse_bt_usage
        from test_bt_usage import usage_line
        first, second = self.chapter('Chapter 1'), self.chapter('Chapter 2')
        q = self.app.translation_queue
        q.add_paths([first, second], 'translate')
        with mock.patch.object(q, 'validate', return_value=True), mock.patch('translation_queue.threading.Thread'):
            q.start()
        for index, values in enumerate((
                [('OCR ', 1000, '0.3334'), ('translation ', 2000, '0.6676'), ('', 3000, '1.001')],
                [('OCR ', 2000, '0.5'), ('translation ', 3000, '1.501'), ('', 5000, '2.001')])):
            for scope, tokens, cost in values + [values[-1]]:
                q.events.put(('usage', index, parse_bt_usage(usage_line(scope, tokens, cost))))
            for event in [('stage_time', index, 'OCR', 5), ('stage_time', index, 'Translation', 10),
                          ('status', index, 'done', ''),
                          ('job_time', index, '2026-09-13T01:00:00+08:00', '2026-09-13T01:00:15+08:00', 15),
                          ('total', index + 1)]:
                q.events.put(event)
            q.poll()
        q.events.put(('run_time', '2026-09-13T01:00:00+08:00', '2026-09-13T01:00:30+08:00', 30))
        q.events.put(('done',))
        q.poll()
        self.assertIn('3.00K', q.usage_labels['OCR'].get())
        self.assertIn('5.00K', q.usage_labels['translation'].get())
        self.assertIn('8.00K', q.usage_labels['total'].get())
        self.assertIn('US$3.01', q.usage_labels['total'].get())  # Round after summing original costs.
        q.open_history()
        window = q.history_window
        self.root.update()
        batch = window.tree.get_children()[0]
        window.load_children(batch)
        folders = window.tree.get_children(batch)
        self.assertEqual(len(folders), 2)
        self.assertFalse(window.tree.item(batch, 'open'))
        self.assertFalse(window.tree.bbox(folders[0]))
        self.assertEqual(window.tree.set(batch, 'tokens'), '8.00K')
        self.assertNotIn('usage', window.tree['columns'])
        for scope in ('OCR', 'translation', 'total'):
            self.assertTrue(window.detail_tables['usage'].exists(scope))
        self.assertEqual(window.detail_tables['usage'].set('total', 'tokens'), '8.00K')
        self.assertNotIn(str(first), detail_values(window))
        window.tree.item(batch, open=True)
        self.root.update_idletasks()
        for folder, tokens, cost in zip(folders, ('3.00K', '5.00K'), ('US$1.01', 'US$2.01')):
            self.assertFalse(window.tree.item(folder, 'open'))
            self.assertTrue(window.tree.bbox(folder))
            self.assertEqual(tokens, window.tree.set(folder, 'tokens'))
            self.assertIn(cost, window.tree.set(folder, 'cost'))
        window.load_children(folders[0])
        scopes = window.tree.get_children(folders[0])
        self.assertEqual([window.tree.item(item, 'text') for item in scopes], ['OCR', '翻譯', '合計'])
        self.assertFalse(window.tree.bbox(scopes[0]))
        window.tree.item(folders[0], open=True)
        self.root.update_idletasks()
        self.assertTrue(window.tree.bbox(scopes[0]))
        self.assertEqual('1.00K', window.tree.set(scopes[0], 'tokens'))
        self.assertEqual(window.tree.set(scopes[0], 'elapsed'), '00:00:05')
        window.tree.selection_set(scopes[0])
        window.show_details()
        self.assertIn(str(first), detail_values(window))
        self.assertNotIn(str(second), detail_values(window))
        self.assertIn('00:00:15', detail_values(window))
        window.refresh()
        self.assertTrue(window.tree.item(batch, 'open'))
        self.assertTrue(window.tree.item(folders[0], 'open'))
        self.assertEqual(window.tree.selection(), (scopes[0],))
        q.add_paths([self.chapter('Chapter 3')], 'translate')
        with mock.patch.object(q, 'validate', return_value=True), mock.patch('translation_queue.threading.Thread'):
            q.start()
        self.assertEqual(q.usage_labels['total'].get(), '尚未回報')
        self.assertEqual(len(find_runs(self.app.history_path)), 2)
        window.refresh()
        self.assertEqual('8.00K', window.tree.set(batch, 'tokens'))

    def test_history_records_checkpoints_usage_failures_and_survives_restart(self):
        from queue_history import find_runs
        from queue_worker import parse_bt_usage, run_jobs
        from test_bt_usage import usage_line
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
            for scope in ('OCR ', 'translation ', ''):
                record = parse_bt_usage(usage_line(scope, cost='2.483284' if count == 1 else 'unavailable',
                                                   subtotal='0.125', unpriced=0 if count == 1 else 1))
                kwargs['usage'](record)
                kwargs['usage'](record)  # Repeated log summaries must not create duplicate charges.
            kwargs['timing']('OCR', 20)
            kwargs['timing']('Translation', 30)
            if count == 2:
                raise RuntimeError('translation failed after usage report')

        def emit(event):
            q.events.put(event)
            if event[0] == 'total':
                q.poll()
                checkpoints.append(find_runs(self.app.history_path)[0])

        with mock.patch('queue_worker.translator_command', return_value=([], self.folder, None)), \
                mock.patch('queue_worker.run_translation', side_effect=translate):
            run_jobs(q.active_jobs, q.settings(), '', True, q.stop, emit)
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
            self.assertEqual(job['usage']['total']['total_tokens'], 1274185)
        self.assertEqual(stored[0]['jobs'][0]['usage']['total']['cost'], '2.483284')
        self.assertEqual(stored[0]['jobs'][1]['usage']['total']['cost'], '0.125')
        self.assertIn('US$2.61', q.usage_labels['total'].get())
        q.clear_completed()
        self.assertEqual(len(find_runs(self.app.history_path)), 1)
        self.root.update_idletasks()
        for handle in self.root.tk.call('after', 'info'):
            self.root.tk.call('after', 'cancel', handle)
        self.root.destroy()
        self.root = tk.Tk()
        self.root.withdraw()
        self.app = comic.FileAggregatorApp(self.root)
        q = self.app.translation_queue
        q.history_button.invoke()
        window = q.history_window
        self.assertEqual(len(window.tree.get_children()), 1)
        self.assertEqual('2.55M', window.tree.set(window.tree.get_children()[0], 'tokens'))
        self.assertIn('US$2.61', detail_values(window))
        batch = window.tree.get_children()[0]
        self.assertFalse(window.tree.item(batch, 'open'))
        window.load_children(batch)
        folder = window.tree.get_children(batch)[1]
        self.assertIn('US$2.61', window.tree.set(batch, 'cost'))
        self.assertIn('US$0.13', window.tree.set(folder, 'cost'))
        self.assertFalse(window.tree.item(folder, 'open'))
        window.tree.item(batch, open=True)
        window.tree.selection_set(folder)
        window.show_details()
        self.assertIn(str(second), detail_values(window))
        self.assertNotIn(str(first), detail_values(window))
        self.assertNotIn('translation failed after usage report', detail_values(window))
        self.assertIn('未能分類', detail_values(window))
        self.assertIn('OpenAI Standard API equivalent (not a bill)', detail_values(window))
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

    def test_pause_resume_keeps_one_batch_usage_and_excludes_waiting_time(self):
        from queue_history import find_runs
        q = self.app.translation_queue
        self.app.komga_path.set(str(self.folder / 'Komga'))
        q.add_paths([self.chapter('Chapter 1'), self.chapter('Chapter 2')], 'cleanup')
        usage = dict(scope='total', total_tokens=1000, requests=1, cost='0.004',
                     missing_usage_requests=0, unpriced_requests=0)
        with mock.patch('translation_queue.threading.Thread') as worker, \
                mock.patch.object(q, 'notify_run') as notify, \
                mock.patch('translation_queue.time.monotonic', return_value=100) as clock:
            q.start(cleanup_confirmed=True)
            batch_id = q.history_run['id']
            q.events.put(('status', 0, 'running', ''))
            q.poll()
            q.pause_button.invoke()
            self.assertTrue(q.pause_requested.is_set())
            self.assertFalse(q.stop.is_set())
            self.assertFalse(q.start_button.instate(['disabled']))
            q.start_button.invoke()  # Cancel a pending pause without starting another worker.
            self.assertFalse(q.pause_requested.is_set())
            q.pause_button.invoke()
            for event in [('bt_progress', 'OCR', 100, 2, 2, '00:00'), ('stage_time', 0, 'OCR', 5),
                          ('usage', 0, usage), ('status', 0, 'done', ''),
                          ('job_time', 0, 'start', 'end', 5), ('total', 1), ('paused', 105)]:
                q.events.put(event)
            clock.return_value = 105
            q.poll()
            self.assertTrue(q.running)
            self.assertTrue(self.app.manga_busy)
            self.assertEqual([job.status for job in q.active_jobs], ['done', 'pending'])
            self.assertEqual(q.label.get(), '已暫停；按「繼續佇列」恢復')
            self.assertFalse(q.stop_button.instate(['disabled']))
            self.assertEqual(q.action_states['翻譯頁數'], 'disabled')
            notify.assert_not_called()
            before = q.usage_labels['total'].get()
            clock.return_value = 1000
            q.poll()
            self.assertIn('00:00:05', q.elapsed_label.get())
            self.assertIn('平均：2.50 秒／頁', q.bt_labels['OCR'].get())
            stored = find_runs(self.app.history_path)
            self.assertEqual(len(stored), 1)
            self.assertEqual(stored[0]['status'], 'running')
            self.assertEqual(stored[0]['elapsed_seconds'], 5)
            q.start_button.invoke()
            self.assertFalse(q.pause_requested.is_set())
            self.assertEqual(q.history_run['id'], batch_id)
            self.assertEqual(q.usage_labels['total'].get(), before)
            self.assertEqual(worker.call_count, 1)
            q.events.put(('resumed', 895))
            q.poll()
            q.poll()
            self.assertIn('00:00:05', q.elapsed_label.get())
            for event in [('status', 1, 'running', ''), ('usage', 1, usage), ('status', 1, 'done', ''),
                          ('job_time', 1, 'resume', 'end', 5), ('total', 2),
                          ('run_time', '2026-09-15T00:00:00+08:00', '2026-09-15T00:15:05+08:00', 10), ('done',)]:
                q.events.put(event)
            clock.return_value = 1005
            q.poll()
            self.assertFalse(q.running)
            self.assertFalse(q.pause_requested.is_set())
            self.assertIsNone(q.paused_at)
            self.assertFalse(self.app.manga_busy)
            self.assertIn('2.00K', q.usage_labels['total'].get())
            self.assertIn('US$0.008000', q.usage_labels['total'].get())
            self.assertIn('00:00:10', q.elapsed_label.get())
            self.assertEqual(q.total['value'], 2)
            notify.assert_called_once()
            stored = find_runs(self.app.history_path)
            self.assertEqual(len(stored), 1)
            self.assertEqual((stored[0]['id'], stored[0]['status'], stored[0]['elapsed_seconds']), (batch_id, 'done', 10))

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
        self.assertIn('狀態 完成', q.bt_labels['Text Detection'].get())
        self.assertIn('狀態 已停止', q.bt_labels['OCR'].get())
        self.assertNotIn('剩餘', q.bt_labels['OCR'].get())
        self.assertIn('狀態 未執行', q.bt_labels['Translation'].get())
        # A late report for this same stopped worker must not restore its ETA.
        q.events.put(('bt_progress', 'OCR', 60, 6, 10, '00:20'))
        q.poll()
        self.assertIn('狀態 已停止', q.bt_labels['OCR'].get())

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
        self.assertIn('狀態 失敗', q.bt_labels['OCR'].get())
        self.assertIn('剩餘 00:00:30', q.bt_labels['Translation'].get())
        q.events.put(('paused', 130))
        q.poll()
        self.assertIn('狀態 已暫停', q.bt_labels['Translation'].get())
        self.assertIn('狀態 失敗', q.bt_labels['OCR'].get())
        q.events.put(('resumed', 30))
        q.poll()
        self.assertIn('剩餘 00:00:30', q.bt_labels['Translation'].get())
        self.assertIn('狀態 失敗', q.bt_labels['OCR'].get())
        q.request_stop()
        self.assertIn('停止中', q.label.get())
        q.events.put(('stage', 'Translation', 60))
        q.poll()
        self.assertIn('停止中', q.label.get())


    def test_four_stage_progress_remains_independent_and_resets_per_job(self):
        from queue_worker import BT_STAGES
        from ui_language import tr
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
            self.assertIn(f'平均：{average} 秒／頁', q.bt_labels[name].get())
        q.events.put(("status", 0, "cancelled", "stop"))
        q.poll()
        self.assertIn(tr("已停止"), q.bt_labels["Translation"].get())
        self.assertNotIn("12:34", q.bt_labels["Translation"].get())
        self.assertIn('平均：180.00 秒／頁', q.bt_labels['Translation'].get())
        q.events.put(("status", 1, "running", ""))
        q.events.put(("bt_reset", 20, {name: name != "OCR" for name in BT_STAGES}))
        q.poll()
        self.assertEqual(q.bt_labels["OCR"].get(), tr("未啟用"))
        self.assertIn("0/20", q.bt_labels["Translation"].get())
        self.assertEqual(q.bt_bars["Text Detection"]["value"], 0)
        self.assertIn('平均：— 秒／頁', q.bt_labels['Translation'].get())
        for event in [('bt_progress', 'Translation', 50, 10, 20, '00:30'),
                      ('stage_time', 1, 'Translation', 30)]:
            q.events.put(event)
        q.poll()
        self.assertIn('平均：3.00 秒／頁', q.bt_labels['Translation'].get())
        self.assertIn('02:00:30', q.time_labels['Translation'].get())  # Batch elapsed must not be the numerator.
        # A new report without valid timing must not reuse the previous report's seconds.
        q.events.put(('bt_progress', 'Translation', 75, 15, 20, None))
        q.poll()
        self.assertIn('平均：— 秒／頁', q.bt_labels['Translation'].get())
        for current, seconds, average in ((None, 30, '—'), (0, 30, '—'), (1000, 1, '<0.01')):
            q.events.put(('bt_progress', 'Translation', 0, current, 1000, None))
            q.events.put(('stage_time', 1, 'Translation', seconds))
            q.poll()
            self.assertIn(f'平均：{average} 秒／頁', q.bt_labels['Translation'].get())

    def test_export_progress_does_not_overwrite_translation_bars(self):
        q = self.app.translation_queue
        q.events.put(("bt_progress", "Translation", 100, 960, 960, "00:00"))
        q.events.put(("stage", "匯出", 50))
        q.poll()
        self.assertEqual(q.stage["value"], 50)
        self.assertEqual(q.stage.winfo_manager(), "pack")
        self.assertEqual(q.bt_bars["Translation"]["value"], 100)
        self.assertIn("960/960", q.bt_labels["Translation"].get())
