import queue
import sys
import tempfile
import threading
import unittest

import tk_support  # noqa: F401  Hides every Tk window the tests open.
from pathlib import Path
from unittest import mock

from queue_worker import Job, run_jobs, run_translation, translator_command
from test_comic_sorting import comic


class TranslationQueueTests(unittest.TestCase):
    def test_run_outcome_ranks_crash_over_stop_and_warnings(self):
        from translation_queue import run_outcome
        cases = [
            ((['done', 'skipped'], True, 'boom'), ('failed', '佇列異常中止：boom')),
            ((['done'], True, None), ('cancelled', '佇列已停止')),
            ((['done', 'prepared', 'skipped'], False, None), ('done', '佇列結束，請查看各項狀態')),
            ((['done', 'failed'], False, None), ('done_warning', '佇列結束，請查看各項狀態')),
            (([], False, None), ('done', '佇列結束，請查看各項狀態')),
        ]
        for args, expected in cases:
            with self.subTest(args=args):
                self.assertEqual(run_outcome(*args), expected)

    def test_clock_text_is_short_and_tolerates_missing_times(self):
        from datetime import datetime
        from translation_queue import clock_text
        now = datetime.now().astimezone()
        self.assertEqual(clock_text(now.replace(hour=13, minute=8).isoformat()), '13:08')
        self.assertEqual(clock_text('2020-09-15T01:00:15+08:00'), '09-15 01:00')
        self.assertEqual((clock_text(None), clock_text('bad')), ('—', '—'))

    def test_selection_details_page_counts(self):
        import tkinter as tk
        from tkinter import ttk
        from translation_queue import TranslationQueue
        root = tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        q = TranslationQueue.__new__(TranslationQueue)
        q.tree = ttk.Treeview(root)
        q.search_after = None
        q.selection_details = tk.StringVar(root)
        first = Job(Path('Manga/Chapter 1'), 'translate')
        second = Job(Path('Manga/Chapter 2'), 'translate', status='done')
        q.jobs = [first, second]
        q.count_cache = {first.path: 5, second.path: 12}
        group = q.tree.insert('', 'end', iid='series:Manga')
        for job in q.jobs:
            q.tree.insert(group, 'end', iid=str(id(job)))
        q.tree.selection_set(group, str(id(first)))
        q.update_selection_details()
        self.assertEqual(q.selection_details.get().splitlines(),
                         ['已選取 2 項', '共 2 項：待執行 1 · 完成 1', '頁數：17 頁（待執行 5 頁）'])
        third = Job(Path('OtherRoot/Manga/Chapter 1'), 'translate')
        q.jobs.append(third)
        other = q.tree.insert('', 'end', iid='series:OtherRoot/Manga')
        q.tree.insert(other, 'end', iid=str(id(third)))
        q.tree.selection_set(group, str(id(first)), other)
        q.update_selection_details()
        self.assertIn('共 3 項，2 部漫畫：待執行 2 · 完成 1', q.selection_details.get())
        q.tree.selection_set(str(id(first)))
        q.update_selection_details()
        self.assertEqual(q.selection_details.get().splitlines(),
                         ['Chapter 1 · 待執行', '動作：翻譯 · 5 頁', str(first.path)])
        q.count_cache.clear()
        q.update_selection_details()
        self.assertIn('1 項計數中', q.selection_details.get())
        q.count_cache[first.path] = None
        q.update_selection_details()
        self.assertIn('1 項無法計數', q.selection_details.get())
        q.tree.selection_remove(*q.tree.selection())
        q.update_selection_details()
        self.assertEqual(q.selection_details.get(), '')

    def test_runtime_selection_after_installation_moves(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            (root / "ballontranslator").mkdir()
            (root / "ballontranslator/__main__.py").touch()
            config = root / "config.json"
            config.write_text("{}")
            venv = root / ".venv/Scripts/python.exe"
            venv.parent.mkdir(parents=True)
            venv.touch()
            for chapter in (None, root / "漫畫"):
                self.assertEqual(translator_command(root, config, chapter=chapter)[0][0], str(venv))
            bundled = root / "ballontrans_pylibs_win/python.exe"
            bundled.parent.mkdir()
            bundled.touch()
            self.assertEqual(translator_command(root, config)[0][0], str(bundled))
            self.assertEqual(translator_command(root, config, venv)[0][0], str(venv))
            with self.assertRaises(ValueError):
                translator_command(root, config, root / "missing.exe")

    def test_installed_runtime_and_unicode_paths(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            (root / "ballontranslator").mkdir()
            (root / "ballontranslator/__main__.py").touch()
            (root / "ballontrans_pylibs_win").mkdir()
            (root / "ballontrans_pylibs_win/python.exe").touch()
            config = root / "config.json"
            config.write_text("{}")
            command, cwd, env = translator_command(root, config, chapter=root / "漫畫 1")
            self.assertEqual(cwd, root.resolve())
            self.assertEqual(command[-1], str(root / "漫畫 1"))
            self.assertEqual(command[0], str(root / "ballontrans_pylibs_win/python.exe"))
            self.assertEqual(env["PYTHONIOENCODING"], "utf-8")

    def test_comma_path_reaches_translator_as_one_directory(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            package = root / "ballontranslator"
            package.mkdir()
            (package / "__init__.py").touch()
            (package / "__main__.py").write_text("from .launch import main\nmain()\n")
            (package / "launch.py").write_text(
                "import argparse\nfrom pathlib import Path\n"
                "parser = argparse.ArgumentParser()\n"
                "parser.add_argument('--config')\n"
                "parser.add_argument('--headless', action='store_true')\n"
                "parser.add_argument('--exec_dirs', default='')\n"
                "args = parser.parse_args()\n"
                "def main():\n"
                "    dirs = args.exec_dirs\n"
                "    if not isinstance(dirs, list): dirs = dirs.split(',')\n"
                "    assert len(dirs) == 1\n"
                "    (Path(dirs[0]) / 'result').mkdir()\n"
                "    print('finished translating all dirs')\n"
                "    input()\n"
            )
            config = root / "config.json"
            config.write_text("{}")
            for name in ("漫畫 1", "系列, 名稱/Chapter '1, 2'"):
                with self.subTest(name=name):
                    chapter = root / name
                    chapter.mkdir(parents=True)
                    run_translation(*translator_command(root, config, sys.executable, chapter),
                                    threading.Event(), lambda *p: None)
                    self.assertTrue((chapter / "result").is_dir())

    def test_process_completion_progress_and_failure(self):
        progress = []
        run_translation([sys.executable, "-u", "-c",
                         "print('Translation: 100%'); print('finished translating all dirs'); input()"],
                        Path.cwd(), None, threading.Event(), lambda *p: progress.append(p))
        self.assertEqual(progress, [("Translation", 100, None, None, None)])
        with self.assertRaises(RuntimeError):
            run_translation([sys.executable, "-c", "input()"], Path.cwd(), None,
                            threading.Event(), lambda *p: None)

    def test_translation_failure_blocks_export_and_cleanup(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "1.png").touch()
            work = root / "mask"
            work.mkdir()
            (work / "keep.png").touch()
            app = comic.FileAggregatorApp.__new__(comic.FileAggregatorApp)
            jobs = [Job(root, "translate"), Job(root, "cleanup")]
            events_queue = queue.Queue()
            stop = threading.Event()
            settings = dict(bt_path="missing", bt_config="missing", bt_python="",
                            bt_export=True, bt_cleanup=True)
            run_jobs(jobs, settings, str(root / "output"), True, stop, events_queue.put)
            self.assertTrue((work / "keep.png").exists())
            self.assertFalse((root / "output").exists())
            events = list(events_queue.queue)
            self.assertEqual(sum(e[0] == "status" and e[2] in ("failed", "blocked") for e in events), 2)

    def test_gui_constructs_and_selection_deduplicates(self):
        import tkinter as tk
        root = tk.Tk()
        root.withdraw()
        try:
            with mock.patch.object(comic, "load_json", return_value={}), mock.patch.object(comic.FileAggregatorApp, "save_settings", return_value=True):
                app = comic.FileAggregatorApp(root)
            with mock.patch.object(app, "save_settings", return_value=True):
                app.translation_queue.add_paths([Path.cwd(), Path.cwd()])
            self.assertEqual(len(app.translation_queue.jobs), 1)
            self.assertEqual(str(app.folder_tree.cget("selectmode")), "extended")
            root.update_idletasks()
        finally:
            root.destroy()
