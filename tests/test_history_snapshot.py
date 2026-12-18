import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from translation_queue import TranslationQueue


class HistorySnapshotTests(unittest.TestCase):
    def test_snapshot_groups_once_and_preserves_per_chapter_values(self):
        q = TranslationQueue.__new__(TranslationQueue)
        q.active_jobs = [SimpleNamespace(status='done', error=''),
                         SimpleNamespace(status='failed', error='timeout'),
                         SimpleNamespace(status='pending', error='')]
        q.history_run = {'jobs': [{'path': str(i), 'stage_seconds': {'stale': 9}} for i in range(3)]}
        q.app = SimpleNamespace(history_path='unused')
        stages = {(0, 'Translation'): 2.5, (1, 'OCR'): 3.0}
        q.stage_times = Mock(items=Mock(return_value=stages.items()))
        with patch('translation_queue.save_run') as save:
            self.assertTrue(q.save_history())
        # The run never reached the pending job: it stays in memory but out of the stored record.
        self.assertEqual([j['path'] for j in save.call_args.args[1]['jobs']], ['0', '1'])
        q.history_run['jobs'][2]['started_at'] = '2026-12-18T12:00:00+08:00'  # Reached, then set back to pending.
        with patch('translation_queue.save_run') as save:
            self.assertTrue(q.save_history(refresh=False))
        self.assertEqual(len(save.call_args.args[1]['jobs']), 3)
        jobs = q.history_run['jobs']
        self.assertEqual([j['stage_seconds'] for j in jobs],
                         [{'Translation': 2.5}, {'OCR': 3.0}, {}])
        self.assertEqual(jobs[1]['error'], 'timeout')
        self.assertEqual(jobs[2]['status'], 'pending')
        q.stage_times.items.assert_called_once_with()
        with patch('translation_queue.save_run'):
            self.assertTrue(q.save_history(refresh=False))
        q.stage_times.items.assert_called_once_with()


if __name__ == '__main__':
    unittest.main()
