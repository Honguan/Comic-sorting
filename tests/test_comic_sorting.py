import importlib.util
import os
import tempfile
import time
import unittest

import tk_support  # noqa: F401  Hides every Tk window the tests open.
import zipfile
from pathlib import Path
from unittest import mock


MODULE_PATH = Path(__file__).parents[1] / "Comic sorting.py"
SPEC = importlib.util.spec_from_file_location("comic_sorting", MODULE_PATH)
comic = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(comic)


def fixture(root):
    series = Path(root) / "漫畫＂系列"
    chapter = series / "Chapter 1"
    result = chapter / "result"
    result.mkdir(parents=True)
    for name in ("10.png", "2.jpg", "1.webp"):
        (result / name).write_bytes(name.encode())
    (result / "data.json").write_text("{}", encoding="utf-8")
    (result / "nested").mkdir()
    (result / "nested" / "3.png").write_bytes(b"nested")
    return series, chapter, result, Path(root) / "Komga"


class ComicSortingTests(unittest.TestCase):
    def test_chapter_parser(self):
        self.assertEqual(comic.chapter_number("Chapter 49.2"), comic.Decimal("49.2"))
        self.assertIsNone(comic.chapter_number("extras"))

    def test_chapter_sort(self):
        names = ["Chapter 49.2", "Chapter 13", "Chapter 12.5", "Chapter 12"]
        self.assertEqual(sorted(names, key=comic.chapter_number),
                         ["Chapter 12", "Chapter 12.5", "Chapter 13", "Chapter 49.2"])

    def test_natural_sort(self):
        names = ["10.png", "2.png", "page10.jpg", "page2.jpg", "001.png"]
        self.assertEqual(sorted(names, key=comic.natural_sort_key),
                         ["001.png", "2.png", "10.png", "page2.jpg", "page10.jpg"])

    def test_unicode_series_path(self):
        name = '＂Ou no Saien＂ no Kishi to, ＂Yasai＂ no Ojou-sama'
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / name
            path.mkdir()
            self.assertEqual(path.name, name)

    def test_image_filter(self):
        with tempfile.TemporaryDirectory() as temp:
            _, _, result, _ = fixture(temp)
            self.assertEqual([path.name for path in comic.image_files(result)],
                             ["1.webp", "2.jpg", "10.png"])

    def test_output_path_mapping(self):
        series = Path("D:/Mangas") / '＂series＂'
        self.assertEqual(comic.output_path_for("D:/Komga", series, series / "Chapter 1"),
                         Path("D:/Komga/＂series＂/Chapter 1.cbz"))

    def test_resource_path_uses_pyinstaller_bundle(self):
        with tempfile.TemporaryDirectory() as temp:
            with mock.patch.object(comic.sys, "_MEIPASS", temp, create=True):
                self.assertEqual(comic.resource_path("assets/icon.ico"),
                                 Path(temp) / "assets" / "icon.ico")

    def test_settings_path_is_bound_to_executable_folder(self):
        with tempfile.TemporaryDirectory() as temp:
            executable = Path(temp) / "Comic sorting.exe"
            with mock.patch.object(comic.sys, "frozen", True, create=True), \
                    mock.patch.object(comic.sys, "executable", str(executable)):
                path = comic.settings_path()
                self.assertEqual(path, executable.parent / "comic-sorting.settings.json")
                self.assertEqual(comic.load_json(path, {}), {})
                comic.save_json(path, {"manga_path": "first", "komga_path": "output"})
                comic.save_json(path, {"manga_path": "rebound", "komga_path": "new-output"})
                self.assertEqual(comic.load_json(path, {}),
                                 {"manga_path": "rebound", "komga_path": "new-output"})

    def test_load_json_rejects_wrong_root_type(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "settings.json"
            path.write_text("[]", encoding="utf-8")
            self.assertEqual(comic.load_json(path, {}), {})

    def test_strict_json_read_preserves_bad_settings_and_accepts_new_installation(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'settings.json'
            self.assertEqual(comic.load_json(path, {}, strict=True), {})
            for data in (b'{broken', b'[]', b'\xff'):
                path.write_bytes(data)
                with mock.patch.object(comic, 'settings_path', return_value=path):
                    with self.assertRaises(ValueError):
                        comic.FileAggregatorApp(mock.Mock())
                self.assertEqual(path.read_bytes(), data)
            path.write_text('{"manga_path": "test"}', encoding='utf-8-sig')
            self.assertEqual(comic.load_json(path, {}, strict=True), {'manga_path': 'test'})
            with mock.patch('builtins.open', side_effect=PermissionError('denied')):
                with self.assertRaises(ValueError):
                    comic.load_json(path, {}, strict=True)

    def test_bad_export_state_blocks_queue_export_without_deleting_data(self):
        import threading
        from queue_worker import Job, run_jobs
        with tempfile.TemporaryDirectory() as temp:
            series, chapter, _, output = fixture(temp)
            archive = comic.output_path_for(output, series, chapter)
            archive.parent.mkdir(parents=True)
            (chapter / 'mask').mkdir()
            sentinel = chapter / 'mask' / 'keep.png'
            state = output / '.comic-sorting-state.json'
            for data in ('{broken', '[]'):
                with self.subTest(data=data):
                    state.write_text(data)
                    archive.write_bytes(b'original archive')
                    sentinel.write_bytes(b'keep')
                    events = []
                    run_jobs([Job(chapter, 'export'), Job(chapter, 'cleanup')], {},
                             str(output), False, threading.Event(), events.append)
                    self.assertEqual([e[2] for e in events if e[0] == 'status'],
                                     ['running', 'failed', 'blocked'])
                    self.assertEqual(state.read_text(), data)
                    self.assertEqual(archive.read_bytes(), b'original archive')
                    self.assertEqual(sentinel.read_bytes(), b'keep')

    def test_settings_save_failure_is_reported(self):
        app = comic.FileAggregatorApp.__new__(comic.FileAggregatorApp)
        value = lambda text: type("Value", (), {"get": lambda self: text})()
        app.base_path = value("manga")
        app.komga_path = value("komga")
        app.skip_unchanged = value(True)
        app.export_webp = value(False)
        app.series_sort, app.series_sort_descending = "updated", True
        app.library_columns = {"pages": value(True)}
        app.window_size, app.window_maximized = None, False
        with mock.patch.object(comic, "save_json", side_effect=OSError("denied")), \
                mock.patch.object(comic.messagebox, "showerror") as error:
            self.assertFalse(app.save_settings())
        self.assertIn("denied", error.call_args.args[1])

    def test_high_level_discovery(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            first = root / "Killer Shark in Another World" / "Chapter 10-42"
            second = root / "29-Years-Old Bachelor" / "Chapter 1"
            (first / "result").mkdir(parents=True)
            (second / "result").mkdir(parents=True)
            (first / "result" / "1.webp").write_bytes(b"first")
            (second / "result" / "1.webp").write_bytes(b"second")

            folders = comic.scan_folder_data(root)[0]

            self.assertEqual([Path(item[0]) for item in folders], [second, first])

    def test_high_level_export_uses_actual_series(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            chapter = root / "Mangas" / "Killer Shark" / "Chapter 10-42"
            result = chapter / "result"
            result.mkdir(parents=True)
            (result / "1.webp").write_bytes(b"image")
            (chapter / "mask").mkdir()
            (chapter / "mask" / "1.png").write_bytes(b"mask")
            (chapter / "inpainted").mkdir()
            (chapter / "inpainted" / "1.png").write_bytes(b"inpainted")
            output_root = root / "Komga"

            comic.export_chapter(chapter.parent, chapter, output_root, {})

            self.assertTrue((output_root / "Killer Shark" / "Chapter 10-42.cbz").is_file())
            self.assertTrue((chapter / "mask" / "1.png").is_file())
            self.assertTrue((chapter / "inpainted" / "1.png").is_file())

    def test_clear_work_folders_preserves_folders_and_other_data(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            mask = root / "Chapter 1" / "Mask"
            inpainted = root / "Chapter 2" / "inpainted"
            result = root / "Chapter 1" / "result"
            mask.mkdir(parents=True)
            inpainted.mkdir(parents=True)
            result.mkdir(parents=True)
            (mask / "1.png").write_bytes(b"mask")
            (mask / "nested").mkdir()
            (mask / "nested" / "2.png").write_bytes(b"nested")
            (inpainted / "1.png").write_bytes(b"inpainted")
            (result / "1.png").write_bytes(b"result")

            output, state = root / 'Komga', {}
            for chapter in (mask.parent, inpainted.parent):
                (chapter / '1.png').write_bytes(b'source')
                (chapter / 'result').mkdir(exist_ok=True)
                (chapter / 'result/1.png').write_bytes(b'result')
                comic.export_chapter(chapter.parent, chapter, output, state)
            comic.save_json(output / '.comic-sorting-state.json', state)
            folders, removed, errors = comic.clear_work_folders(root, output)

            self.assertEqual((folders, removed, errors), (2, 3, []))
            self.assertFalse(mask.exists())
            self.assertFalse(inpainted.exists())
            self.assertTrue((result / "1.png").is_file())

    def test_failed_export_preserves_work_folders(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            chapter = root / "Mangas" / "Series" / "Chapter 1"
            mask = chapter / "mask"
            mask.mkdir(parents=True)
            (mask / "1.png").write_bytes(b"mask")

            with self.assertRaises(ValueError):
                comic.export_chapter(chapter.parent, chapter, root / "Komga", {})

            self.assertTrue((mask / "1.png").is_file())

    def test_manual_export_preserves_work_files_until_explicit_cleanup(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            selected = root / "Mangas" / "Series" / "Chapter 1"
            unselected = root / "Mangas" / "Series" / "Chapter 2"
            (selected / "result").mkdir(parents=True)
            (selected / "result" / "1.png").write_bytes(b"result")
            for chapter in (selected, unselected):
                (chapter / "mask").mkdir(parents=True, exist_ok=True)
                (chapter / "mask" / "1.png").write_bytes(b"mask")
            state = {}
            comic.export_chapter(selected.parent, selected, root / "Komga", state)
            comic.save_json(root / "Komga" / ".comic-sorting-state.json", state)

            self.assertTrue((selected / "mask" / "1.png").is_file())
            self.assertTrue((unselected / "mask" / "1.png").is_file())
            self.assertEqual(comic.clear_work_folders(selected, root / "Komga"), (1, 1, []))
            self.assertTrue((unselected / "mask" / "1.png").is_file())

    def test_parallel_atomic_writes_keep_complete_outputs_and_unrelated_temp_files(self):
        from concurrent.futures import ThreadPoolExecutor
        import json
        import threading
        with tempfile.TemporaryDirectory() as temp:
            _, _, result, root = fixture(temp)
            root.mkdir()
            state = root / 'state.json'
            archive = root / 'chapter.cbz'
            sentinels = [state.with_suffix('.json.tmp'), archive.with_suffix('.cbz.tmp')]
            for path in sentinels:
                path.write_bytes(b'unrelated')
            barrier = threading.Barrier(2)
            dump = json.dump
            def concurrent_dump(*args, **kwargs):
                dump(*args, **kwargs)
                barrier.wait(timeout=5)
            with ThreadPoolExecutor(max_workers=2) as pool:
                with mock.patch('comic_core.json.dump', side_effect=concurrent_dump):
                    futures = [pool.submit(comic.save_json, state, {'writer': index}) for index in (1, 2)]
                    for future in futures:
                        future.result(timeout=10)
                self.assertIn(json.loads(state.read_text()), [{'writer': 1}, {'writer': 2}])
                image = comic.image_files(result)[0]
                futures = [pool.submit(comic.create_cbz, [image], archive,
                                       lambda *_: barrier.wait(timeout=5)) for _ in range(2)]
                for future in futures:
                    future.result(timeout=10)
            comic.validate_cbz(archive, [image])
            for path in sentinels:
                self.assertEqual(path.read_bytes(), b'unrelated')
            self.assertEqual(set(root.iterdir()), {state, archive, *sentinels})

    def test_create_cbz(self):
        with tempfile.TemporaryDirectory() as temp:
            series, chapter, _, output_root = fixture(temp)
            action, output = comic.export_chapter(series, chapter, output_root, {})
            self.assertEqual((action, output.is_file()), ("created", True))
            with zipfile.ZipFile(output) as cbz:
                self.assertIsNone(cbz.testzip())

    def test_cbz_root_entries(self):
        with tempfile.TemporaryDirectory() as temp:
            series, chapter, _, output_root = fixture(temp)
            _, output = comic.export_chapter(series, chapter, output_root, {})
            with zipfile.ZipFile(output) as cbz:
                self.assertEqual(cbz.namelist(), ["1.webp", "2.jpg", "10.png"])

    def test_incremental_skip(self):
        with tempfile.TemporaryDirectory() as temp:
            series, chapter, _, output_root = fixture(temp)
            state = {}
            comic.export_chapter(series, chapter, output_root, state)
            self.assertEqual(comic.export_chapter(series, chapter, output_root, state)[0], "skipped")

    def test_incremental_update(self):
        with tempfile.TemporaryDirectory() as temp:
            series, chapter, result, output_root = fixture(temp)
            state = {}
            comic.export_chapter(series, chapter, output_root, state)
            time.sleep(0.01)
            (result / "2.jpg").write_bytes(b"changed")
            self.assertEqual(comic.export_chapter(series, chapter, output_root, state)[0], "updated")

    def test_atomic_replace(self):
        with tempfile.TemporaryDirectory() as temp:
            series, chapter, result, output_root = fixture(temp)
            _, output = comic.export_chapter(series, chapter, output_root, {})
            original = output.read_bytes()
            with self.assertRaises(OSError):
                comic.create_cbz(comic.image_files(result), output,
                                 lambda *_: (_ for _ in ()).throw(OSError("stop")))
            self.assertEqual(output.read_bytes(), original)
            self.assertEqual(list(output.parent.glob('*.tmp')), [])

    def test_translation_states(self):
        with tempfile.TemporaryDirectory() as temp:
            chapter = Path(temp) / "Chapter 1"
            chapter.mkdir()
            self.assertEqual(comic.translation_status(chapter)[0], "未翻譯")
            (chapter / "result").mkdir()
            self.assertEqual(comic.translation_status(chapter)[0], "結果為空")
            (chapter / "result" / "1.png").write_bytes(b"image")
            self.assertEqual(comic.translation_status(chapter)[0], "可匯出")

    def test_translation_status_accepts_result_case(self):
        with tempfile.TemporaryDirectory() as temp:
            chapter = Path(temp) / "Chapter 1"
            result = chapter / "Result"
            result.mkdir(parents=True)
            (result / "1.png").write_bytes(b"image")
            self.assertEqual(comic.translation_status(chapter)[0], "可匯出")

    def test_scan_does_not_stat_each_source_image(self):
        with tempfile.TemporaryDirectory() as temp:
            chapter = Path(temp) / 'Series' / 'Chapter 1'
            chapter.mkdir(parents=True)
            image = chapter / '1.png'
            image.touch()
            os.utime(image, (200, 200))
            os.utime(chapter, (100, 100))
            original_stat = Path.stat
            def checked_stat(path, *args, **kwargs):
                if path == image:
                    self.fail('scan must reuse directory metadata instead of stat per image')
                return original_stat(path, *args, **kwargs)
            with mock.patch.object(Path, 'stat', checked_stat):
                data = comic.FileAggregatorApp.scan_folder_data(Path(temp))
            self.assertEqual(data[2][chapter], 200)
            self.assertEqual(data[6][chapter], 1)

    def test_updated_at_uses_newest_image(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp) / "Chapter 1"
            folder.mkdir()
            older = folder / "1.png"
            newer = folder / "2.png"
            older.write_bytes(b"old")
            newer.write_bytes(b"new")
            os.utime(older, (100, 100))
            os.utime(newer, (200, 200))
            os.utime(folder, (50, 50))

            self.assertEqual(comic.updated_at(folder, [older, newer]), 200)
            self.assertEqual(comic.updated_at(folder, [older]), 100)
            result = folder / 'result'
            result.mkdir()
            translated = result / '1.png'
            translated.touch()
            os.utime(translated, (300, 300))
            os.utime(folder, (50, 50))
            self.assertEqual(comic.updated_at(folder, [older, translated]), 300)
            newer.unlink()
            with self.assertRaises(FileNotFoundError):
                comic.updated_at(folder, [newer])

    def test_folder_size_and_format(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            (folder / "nested").mkdir()
            (folder / "1.bin").write_bytes(b"a" * 1024)
            (folder / "nested" / "2.bin").write_bytes(b"b" * 512)

            self.assertEqual(comic.folder_size(folder), 1536)
            self.assertEqual(comic.format_size(1536), "1.5 KB")

    def test_tree_numbers_series_by_time_and_chapters_by_number(self):
        import tkinter as tk
        from ui_interactions import LibraryTree
        window = tk.Tk()
        window.withdraw()
        window.update_idletasks()
        self.addCleanup(window.destroy)

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for series, chapter, modified in (("Newer", 10, 300), ("Newer", 2, 200),
                                               ("Older", 1, 100)):
                result = root / series / f"Chapter {chapter}" / "result"
                result.mkdir(parents=True)
                image = result / "1.webp"
                image.write_bytes(b"image")
                os.utime(image, (modified, modified))
                os.utime(result.parent, (modified, modified))
            app = comic.FileAggregatorApp.__new__(comic.FileAggregatorApp)
            app.folder_tree = LibraryTree(window, app.load_series_children)
            app.library_empty = tk.Label(window)
            app.base_path = type("Value", (), {"get": lambda self: str(root)})()
            app.scan_data = None
            app.series_sort, app.series_sort_descending = "updated", True
            app.manga_busy = False
            app.selection_text = mock.Mock()
            app.current_series = mock.Mock()
            app.folder_details = mock.Mock()
            app.tree_items = {}
            app.search_text = type("Value", (), {"get": lambda self: ""})()
            app.applied_query, app.expanded_series = "", set()
            app.scan_status_text = type("Value", (), {"set": lambda self, value: None})()

            app.apply_scan_data(root, app.scan_folder_data(root))

            tree = app.folder_tree
            parents = tree.get_children()
            self.assertEqual([tree.item(item, 'text') for item in parents], ['1. Newer', '2. Older'])
            self.assertEqual(len(app.tree_items), 2)
            newer_children = tree.get_children(parents[0])
            self.assertEqual([tree.item(item, 'text') for item in newer_children], ['1. Chapter 2', '2. Chapter 10'])
            self.assertEqual(len(app.tree_items), 4)
    def test_background_workers_report_completion(self):
        with tempfile.TemporaryDirectory() as temp:
            series, chapter, _, _ = fixture(temp)
            app = comic.FileAggregatorApp.__new__(comic.FileAggregatorApp)
            app.scan_events = comic.queue.Queue()

            app.scan_worker(series)
            scan_event = app.scan_events.get_nowait()
            self.assertEqual((scan_event[0], len(scan_event[2][0])), ("done", 1))
            self.assertIn(chapter, scan_event[2][4])

    def test_progress_bars_are_shown_and_hidden(self):
        class Progress:
            def __init__(self):
                self.visible = False
                self.stopped = False

            def configure(self, **kwargs):
                self.options = kwargs

            def pack(self, **kwargs):
                self.visible = True
                self.pack_options = kwargs

            def stop(self):
                self.stopped = True

            def pack_forget(self):
                self.visible = False

        app = comic.FileAggregatorApp.__new__(comic.FileAggregatorApp)
        app.scan_progress = Progress()
        app.scan_status_label = object()

        app.show_scan_progress("indeterminate")
        self.assertTrue(app.scan_progress.visible)

        app.hide_scan_progress()
        self.assertFalse(app.scan_progress.visible)
        self.assertTrue(app.scan_progress.stopped)


if __name__ == "__main__":
    unittest.main()


class RescanSeriesTests(unittest.TestCase):
    def test_rescan_series_matches_a_full_scan_for_the_touched_series_only(self):
        from comic_core import rescan_series, scan_folder_data
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp).resolve()
            def chapter(series, name):
                path = base / series / name
                path.mkdir(parents=True)
                (path / "1.png").write_bytes(b"image")
                return path
            for series in ("Alpha", "Beta"):
                chapter(series, "Chapter 1")
            before = scan_folder_data(base)
            chapter("Alpha", "Chapter 2")
            expected = scan_folder_data(base)
            chapter("Beta", "Chapter 2")  # Not rescanned, so it must stay unseen.
            self.assertEqual(rescan_series(base, before, {base / "Alpha"}), expected)
            import shutil
            shutil.rmtree(base / "Alpha")
            shutil.rmtree(base / "Beta" / "Chapter 2")
            self.assertEqual(rescan_series(base, before, {base / "Alpha"}), scan_folder_data(base))
            self.assertEqual(rescan_series(base, before, {base}), scan_folder_data(base))
