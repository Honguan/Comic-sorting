import os
import queue
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from comic_core import clear_work_folders, export_chapter, load_json, remove_completed_series, save_json
from queue_worker import Job, run_jobs
from test_comic_sorting import comic


class SeriesCleanupTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.mangas = self.base / 'Mangas'
        self.series = self.mangas / 'Series'
        self.output = self.base / 'Komga'
        self.chapters = [self.series / f'Chapter {n}' for n in (1, 2)]
        for chapter in self.chapters:
            (chapter / 'mask').mkdir(parents=True)
            (chapter / 'mask/1.png').write_bytes(b'mask')
            (chapter / '1.png').write_bytes(b'source')
        self.recycled = []
        recycle = mock.patch('windows_recycle.recycle_folder', side_effect=self.recycle)
        recycle.start()
        self.addCleanup(recycle.stop)

    def recycle(self, path):
        self.recycled.append(path.name)
        path.rename(self.base / f'recycled-{path.name}')

    def export(self, chapter):
        (chapter / 'result').mkdir(exist_ok=True)
        (chapter / 'result/1.png').write_bytes(b'translated')
        state_file = self.output / '.comic-sorting-state.json'
        state = load_json(state_file, {})
        _, archive = export_chapter(chapter.parent, chapter, self.output, state)
        save_json(state_file, state)
        return archive

    def test_result_is_cleared_only_after_verified_export(self):
        (self.chapters[0] / 'result').mkdir()
        (self.chapters[0] / 'result/1.png').write_bytes(b'translated')
        _, removed, errors = clear_work_folders(self.chapters[0], self.output, include_result=True)
        self.assertEqual(removed, 0)
        self.assertTrue(errors)
        self.assertTrue((self.chapters[0] / 'result/1.png').exists())
        archive = self.export(self.chapters[0])
        self.assertEqual(clear_work_folders(self.chapters[0], self.output, include_result=True), (2, 2, []))
        self.assertFalse((self.chapters[0] / 'result').exists())
        self.assertEqual((self.chapters[0] / '1.png').read_bytes(), b'source')
        self.assertTrue(archive.is_file())

    def test_series_is_recycled_only_when_every_chapter_is_exported(self):
        self.export(self.chapters[0])
        with self.assertRaisesRegex(ValueError, 'Chapter 2'):
            remove_completed_series(self.series, self.output, self.mangas)
        self.assertEqual(self.recycled, [])
        archive = self.export(self.chapters[1])
        # Clearing result and uploading (deleting) the CBZ must not lose the export proof.
        for chapter in self.chapters:
            clear_work_folders(chapter, self.output, include_result=True)
        archive.unlink()
        self.assertEqual(remove_completed_series(self.series, self.output, self.mangas), 2)
        self.assertEqual(self.recycled, ['Series'])
        self.assertTrue(self.mangas.is_dir())

    def test_changed_source_or_loose_images_keep_the_series(self):
        for chapter in self.chapters:
            self.export(chapter)
        source = self.chapters[1] / '1.png'
        source.write_bytes(b'new source page')
        with self.assertRaisesRegex(ValueError, 'Chapter 2'):
            remove_completed_series(self.series, self.output, self.mangas)
        self.export(self.chapters[1])
        (self.series / 'cover.jpg').write_bytes(b'cover')
        with self.assertRaises(ValueError):
            remove_completed_series(self.series, self.output, self.mangas)
        self.assertEqual(self.recycled, [])

    def test_translation_result_points_at_komga_folder_after_cloud_copy_replaces_the_cbz(self):
        from queue_worker import complete_job
        settings = dict(bt_export=True, gcs_upload=dict(bucket='example-bucket', prefix='lib', delete=True))
        for keep_other in (True, False):
            with self.subTest(keep_other=keep_other):
                chapter = self.chapters[0]
                (chapter / 'result').mkdir(exist_ok=True)
                (chapter / 'result/1.png').write_bytes(b'translated')
                series = self.output / 'Series'
                if keep_other:
                    series.mkdir(parents=True, exist_ok=True)
                    (series / 'Other.cbz').write_bytes(b'PK')
                    self.addCleanup((series / 'Other.cbz').unlink, missing_ok=True)
                events = []
                with mock.patch('gcs_client.upload_verified'):
                    complete_job(Job(chapter, 'translate'), 0, chapter, (True, '', None, chapter / 'result'), settings,
                                 str(self.output), True, threading.Event(), events.append, 'job', None)
                (series / 'Other.cbz').unlink(missing_ok=True)
                self.assertFalse((series / 'Chapter 1.cbz').exists())
                # Compare resolved paths: CI's temp folder is an 8.3 short name (RUNNER~1).
                self.assertEqual([(e[0], Path(e[1]).resolve()) for e in events if e[0] == 'result'],
                                 [('result', series.resolve())] if keep_other else [])

    def test_queue_uploads_before_cleaning_and_keeps_everything_on_failure(self):
        chapter = self.chapters[0]
        (chapter / 'result').mkdir()
        (chapter / 'result/1.png').write_bytes(b'translated')
        settings = dict(bt_export=True, bt_cleanup=True, bt_cleanup_result=True,
                        gcs_upload=dict(bucket='example-bucket', prefix='lib', delete=True))
        archive = self.output / 'Series' / 'Chapter 1.cbz'
        uploads = []

        def upload(config, path, name, stop):
            self.assertTrue((chapter / 'result/1.png').exists())  # nothing cleaned before the upload
            uploads.append((name, path.read_bytes()[:2]))
            if len(uploads) == 1:
                raise OSError('network down')

        events = []
        with mock.patch('gcs_client.upload_verified', side_effect=upload):
            run_jobs([Job(chapter, 'export')], settings, str(self.output), True, threading.Event(), events.append)
            status = [e for e in events if e[0] == 'status'][-1]
            self.assertEqual(status[2], 'done_warning')
            self.assertIn('network down', status[3])
            self.assertTrue(archive.is_file() and (chapter / 'result/1.png').exists() and (chapter / 'mask/1.png').exists())
            events.clear()
            run_jobs([Job(chapter, 'export')], settings, str(self.output), True, threading.Event(), events.append)
        self.assertIn(('status', 0, 'done', ''), events)
        self.assertEqual(uploads[-1], ('lib/Series/Chapter 1.cbz', b'PK'))
        self.assertFalse(archive.exists() or (chapter / 'result/1.png').exists() or (chapter / 'mask/1.png').exists())
        self.assertEqual((chapter / '1.png').read_bytes(), b'source')
        from comic_core import load_export_state
        self.assertTrue(load_export_state(self.output, strict=True))  # the export record was saved

    def test_uploaded_chapter_is_done_even_when_cleanup_is_stopped_or_a_file_is_locked(self):
        import comic_core
        from queue_markers import TRANSLATED, mark_translated
        settings = dict(bt_export=True, bt_cleanup=True, bt_cleanup_result=True,
                        gcs_upload=dict(bucket='example-bucket', prefix='lib', delete=True))
        real_clear, real_unlink = comic_core.clear_work_folders, Path.unlink
        archive = self.output / 'Series' / 'Chapter 1.cbz'
        chapter = self.chapters[0]
        for scenario in ('stop', 'locked mask', 'locked cbz'):
            with self.subTest(scenario=scenario):
                for folder in ('result', 'mask'):
                    (chapter / folder).mkdir(exist_ok=True)
                    (chapter / folder / '1.png').write_bytes(b'image')
                mark_translated(chapter, [chapter / '1.png'])
                stop, events = threading.Event(), []

                def clear(*args, **kwargs):
                    if scenario == 'stop':
                        stop.set()
                    return real_clear(*args, **kwargs)

                def unlink(path, *args, **kwargs):
                    if (scenario == 'locked mask' and path.parent.name == 'mask') or (
                            scenario == 'locked cbz' and path.name == 'Chapter 1.cbz'):
                        raise PermissionError(13, 'used by another process')
                    return real_unlink(path, *args, **kwargs)
                with mock.patch('gcs_client.upload_verified'), mock.patch('queue_worker.clear_work_folders', side_effect=clear), \
                        mock.patch.object(Path, 'unlink', unlink):
                    run_jobs([Job(chapter, 'export')], settings, str(self.output), False, stop, events.append)
                status = [e for e in events if e[0] == 'status'][-1]
                self.assertEqual(status[2], 'done')
                self.assertEqual('used by another process' in status[3], scenario != 'stop')
                self.assertEqual(archive.exists(), scenario != 'stop')

    def test_queue_clears_result_and_recycles_finished_series(self):
        self.export(self.chapters[0])
        (self.chapters[1] / 'result').mkdir()
        (self.chapters[1] / 'result/1.png').write_bytes(b'translated')
        settings = dict(bt_export=True, bt_cleanup=True, bt_cleanup_result=True, bt_remove_series=True,
                        manga_root=str(self.mangas))
        events = []
        run_jobs([Job(self.chapters[0], 'export')], settings, str(self.output), True, threading.Event(), events.append)
        self.assertIn(('status', 0, 'done', ''), events)
        self.assertFalse((self.chapters[0] / 'result').exists())
        self.assertEqual(self.recycled, [])  # Chapter 2 is not exported yet.
        events.clear()
        run_jobs([Job(self.chapters[1], 'export')], settings, str(self.output), True, threading.Event(), events.append)
        self.assertEqual(self.recycled, ['Series'])
        self.assertTrue(any(e[0] == 'status' and e[2] == 'done' and '資源回收筒' in e[3] for e in events))

    def test_queue_never_treats_the_manga_root_as_a_series(self):
        oneshot = self.mangas / 'Oneshot 1'
        oneshot.mkdir()
        (oneshot / '1.png').write_bytes(b'source')
        self.export(oneshot)
        settings = dict(bt_export=True, bt_remove_series=True, manga_root=str(self.mangas))
        events = []
        run_jobs([Job(oneshot, 'export')], settings, str(self.output), True, threading.Event(), events.append)
        self.assertIn(('status', 0, 'done', ''), events)
        self.assertEqual(self.recycled, [])
        self.assertTrue(self.mangas.is_dir())

    def test_library_cleanup_button_recycles_only_finished_series(self):
        for chapter in self.chapters:
            self.export(chapter)
        other = self.mangas / 'Other' / 'Chapter 1'
        other.mkdir(parents=True)
        (other / '1.png').write_bytes(b'untranslated')
        extra = self.mangas / 'Third' / 'Extra'
        extra.mkdir(parents=True)
        (extra / 'cover.png').write_bytes(b'cover')
        app = SimpleNamespace(events=queue.Queue())
        comic.FileAggregatorApp.cleanup_worker(app, self.mangas, self.output, False, True)
        _, (_folders, removed, errors), series_removed, series_kept, chapters_kept = app.events.get_nowait()
        self.assertEqual((series_removed, series_kept, chapters_kept, errors), (1, 2, 0, []))
        self.assertEqual(self.recycled, ['Series'])
        self.assertTrue(other.is_dir() and extra.is_dir())
        with self.assertRaisesRegex(ValueError, 'Extra'):
            remove_completed_series(extra.parent, self.output, self.mangas)


if __name__ == '__main__':
    unittest.main()
