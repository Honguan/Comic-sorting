import copy
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from queue_history import find_runs, history_totals, save_run


class HistoryStorageTests(unittest.TestCase):
    def test_grand_totals_count_every_run_without_decoding_records(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'history.sqlite3'
            for index in range(1000):
                save_run(path, dict(id=str(index), started_at='2026-10-01', elapsed_seconds=1, jobs=[
                    dict(path='Chapter', status='done'), dict(path='Other', status='done_warning'),
                    dict(path='Failed', status='failed')]))
            with patch('queue_history.json.loads', side_effect=AssertionError('decoded a run')):
                result = history_totals(path)
        self.assertEqual(result, dict(runs=1000, jobs=2000, elapsed_seconds=1000))

    def test_updated_checkpoint_search_uses_current_paths(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'history.sqlite3'
            record = dict(id='same', started_at='2026-10-01', jobs=[dict(path='Old manga')])
            save_run(path, record)
            record['jobs'] = [dict(path='New manga')]
            save_run(path, record)
            self.assertEqual(find_runs(path, 'Old manga'), [])
            self.assertEqual(find_runs(path, 'New manga'), [record])

    def test_history_pages_keep_identical_timestamp_order_and_filters(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'history.sqlite3'
            for i in range(7):
                save_run(path, dict(id=str(i), started_at='2026-10-01', jobs=[dict(path='Manga')]))
            seen = []
            for offset in range(0, 7, 2):
                seen.extend(r['id'] for r in find_runs(path, 'Manga', limit=2, offset=offset))
            self.assertEqual(seen, [str(i) for i in reversed(range(7))])
            self.assertEqual(find_runs(path, 'different', limit=2, offset=2), [])

    def test_grand_totals_include_all_runs_without_double_counting(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'history.sqlite3'
            empty = history_totals(path)
            self.assertEqual((empty['runs'], empty['jobs'], empty['elapsed_seconds']), (0, 0, 0))
            self.assertFalse(path.exists())
            for index in range(200):
                save_run(path, dict(id=str(index), started_at='2026-09-15', elapsed_seconds=1.25, jobs=[
                    dict(path='Chapter 1', status='done')]))
            save_run(path, dict(id='legacy', started_at='2026-09-14', elapsed_seconds=None, jobs=[
                dict(path='Older', status='failed', error='old')]))
            for name, seconds in (('unknown', 15), ('zero', 35)):
                record = dict(id=name, started_at='2026-09-14', elapsed_seconds=seconds, jobs=[
                    dict(path=name, status='cancelled')])
                save_run(path, record)
                save_run(path, record)  # Updating a checkpoint must not add a second batch.
            original = path.read_bytes()
            self.assertEqual(len(find_runs(path)), 200)
            result = history_totals(path)
            self.assertEqual((result['runs'], result['jobs'], result['elapsed_seconds']), (203, 200, 300))
            self.assertEqual(path.read_bytes(), original)

    def test_legacy_history_adds_sort_index_on_save_and_keeps_latest_200_order(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'history.sqlite3'
            records = [dict(id=str(i), started_at=f'2026-09-14T12:00:{i % 60:02}+08:00', jobs=[])
                       for i in range(205)]
            db = sqlite3.connect(path)
            try:
                db.execute('CREATE TABLE runs(id TEXT PRIMARY KEY, started_at TEXT NOT NULL, paths TEXT NOT NULL, data TEXT NOT NULL)')
                db.executemany('INSERT INTO runs VALUES(?,?,?,?)',
                               [(r['id'], r['started_at'], '', json.dumps(r)) for r in records])
                db.commit()
            finally:
                db.close()
            original = path.read_bytes()
            before = find_runs(path)
            self.assertEqual(len(before), 200)
            self.assertEqual(path.read_bytes(), original)
            save_run(path, records[0])
            self.assertEqual(find_runs(path), before)
            db = sqlite3.connect(path)
            try:
                plan = db.execute('EXPLAIN QUERY PLAN SELECT data FROM runs ORDER BY started_at DESC, rowid DESC LIMIT 200').fetchall()
                self.assertTrue(any('USING INDEX runs_started_at' in row[3] for row in plan), plan)
                self.assertFalse(any('TEMP B-TREE' in row[3] for row in plan), plan)
            finally:
                db.close()

    def test_updates_and_search_without_double_counting(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'history 中文.sqlite3'
            self.assertEqual(find_runs(path), [])
            self.assertFalse(path.exists())
            record = dict(id='run-one', started_at='2026-09-13T01:02:03+08:00', status='running',
                          jobs=[dict(path='D:/Mangas/漫畫 100%_Test/Chapter 1')])
            save_run(path, record)
            record['status'] = 'done'
            save_run(path, record)
            stored = find_runs(path, '100%_test', '2026-09-13', '2026-09-13')
            self.assertEqual(len(stored), 1)
            self.assertEqual(stored[0]['status'], 'done')
            other = copy.deepcopy(record)
            other.update(id='run-two', started_at='2026-09-14T10:00:00+08:00')
            save_run(path, other)
            self.assertEqual([row['id'] for row in find_runs(path)], ['run-two', 'run-one'])
            self.assertEqual(len(find_runs(path, start='2026-09-14')), 1)
            self.assertEqual(find_runs(path, "' OR 1=1 --"), [])
            for start, end in [('bad-date', ''), ('2026-09-14', '2026-09-13')]:
                with self.assertRaises(ValueError):
                    find_runs(path, start=start, end=end)

    def test_corrupt_history_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'history.sqlite3'
            original = b'not a database'
            path.write_bytes(original)
            with self.assertRaises(sqlite3.Error):
                save_run(path, dict(id='run', started_at='2026-09-13', jobs=[]))
            with self.assertRaises(sqlite3.Error):
                find_runs(path)
            self.assertEqual(path.read_bytes(), original)
