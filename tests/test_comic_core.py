import os
import stat
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from comic_core import clear_work_folders, create_cbz, delete_manga_folder, export_chapter, load_json, missing_pages, save_json, validate_cbz

if os.name == "nt":
    from _winapi import CreateJunction


class LibraryScanTests(unittest.TestCase):
    def test_missing_pages_only_judges_plain_page_numbers(self):
        for names, expected in (('01 02 04', [3]), ('02 03', [1]), ('00 01 02', []), ('', []),
                                ('cover 01 03', []), ('1700000000 1700000009', [])):
            self.assertEqual(missing_pages([Path(name + '.jpg') for name in names.split()]), expected, names)

    def test_scan_reuses_directory_entries_and_preserves_metadata(self):
        from collections import Counter
        from comic_core import scan_folder_data, folder_size, updated_at, image_files
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            chapter = base / 'Series' / 'Chapter 1'
            result = chapter / 'RESULT'
            result.mkdir(parents=True)
            (chapter / '1.png').write_bytes(b'source')
            (result / '1.webp').write_bytes(b'translated')
            (chapter / 'mask').mkdir()
            (chapter / 'mask' / 'work.bin').write_bytes(b'work')
            expected_size = folder_size(chapter)
            expected_time = updated_at(chapter, image_files(result))
            with mock.patch('comic_core.os.scandir', wraps=os.scandir) as listing:
                data = scan_folder_data(base)
            counts = Counter(Path(call.args[0]) for call in listing.call_args_list)
            self.assertEqual(counts[chapter], 1)
            self.assertEqual(counts[result], 1)
            self.assertEqual(data[3][chapter], expected_size)
            self.assertEqual(data[2][chapter], expected_time)
            self.assertEqual(data[6][chapter], 1)
            self.assertIn(chapter, data[4])

    def test_scan_path_allocations_do_not_scale_with_page_count(self):
        from comic_core import scan_folder_data
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            chapter = base / 'Series' / 'Chapter 1'
            result = chapter / 'result'
            result.mkdir(parents=True)
            (chapter / '1.png').write_bytes(b'source')
            (result / '1.webp').write_bytes(b'translated')
            with mock.patch('comic_core.Path', wraps=Path) as paths:
                scan_folder_data(base)
                allocations = paths.call_count
            for number in range(2, 129):
                (chapter / f'{number}.png').write_bytes(b'source')
                (result / f'{number}.webp').write_bytes(b'translated')
            with mock.patch('comic_core.Path', wraps=Path) as paths:
                data = scan_folder_data(base)
            self.assertEqual(paths.call_count, allocations)
            self.assertEqual(data[6][chapter], 128)
            self.assertEqual(data[3][chapter], 128 * (len(b'source') + len(b'translated')))
            self.assertIn(chapter, data[4])
            (chapter / '1.jpg').write_bytes(b'additional source')
            self.assertNotIn(chapter, scan_folder_data(base)[4])
            (result / '1.png').write_bytes(b'exact png result')
            self.assertNotIn(chapter, scan_folder_data(base)[4])
            (result / '1.jpg').write_bytes(b'exact jpg result')
            self.assertIn(chapter, scan_folder_data(base)[4])


    def test_scan_reports_progress_without_changing_data(self):
        from comic_core import scan_folder_data
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            for number in range(129):
                chapter = base / 'Series' / f'Chapter {number}'
                chapter.mkdir(parents=True)
                (chapter / '1.png').write_bytes(b'page')
                os.utime(chapter / '1.png', (100, 100))
                os.utime(chapter, (100, 100))
            counts = []
            self.assertEqual(scan_folder_data(base, progress=counts.append), scan_folder_data(base))
            self.assertEqual(counts, [128])


class FolderDeletionTests(unittest.TestCase):
    def test_deletes_only_selected_subtree_and_rejects_root_or_external_paths(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp).resolve()
            root = base / "Comics"
            chapter = root / "Series" / "Chapter 1"
            (chapter / "result").mkdir(parents=True)
            (chapter / "result/1.png").write_bytes(b"translated")
            keep = root / "Series" / "Chapter 2"
            keep.mkdir()
            sentinel = keep / "1.png"
            sentinel.write_bytes(b"keep")
            recycle = mock.patch("windows_recycle.recycle_folder", side_effect=lambda path: path.rename(base / f"recycled-{path.name}"))
            recycle.start()
            self.addCleanup(recycle.stop)
            for target in (root, base, root / "..", base / "outside"):
                with self.assertRaises(ValueError):
                    delete_manga_folder(target, root)
            delete_manga_folder(chapter, root)
            self.assertFalse(chapter.exists())
            self.assertEqual((base / "recycled-Chapter 1/result/1.png").read_bytes(), b"translated")
            self.assertEqual(sentinel.read_bytes(), b"keep")
            with mock.patch("windows_recycle.recycle_folder", side_effect=PermissionError("locked")):
                with self.assertRaises(PermissionError):
                    delete_manga_folder(keep, root)
            self.assertEqual(sentinel.read_bytes(), b"keep")
            delete_manga_folder(keep.parent, root)
            self.assertTrue(root.is_dir())
            self.assertEqual(list(root.iterdir()), [])

    @unittest.skipUnless(os.name == "nt", "Windows junctions require Windows")
    def test_junctions_are_rejected_before_deleting_any_files(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp).resolve()
            root = base / "Comics"
            chapter = root / "Series" / "Chapter 1"
            chapter.mkdir(parents=True)
            external = base / "External"
            external.mkdir()
            sentinel = external / "keep.png"
            sentinel.write_bytes(b"external")
            local = chapter / "keep.png"
            local.write_bytes(b"local")
            link = chapter / "linked"
            CreateJunction(str(external), str(link))
            try:
                for target in (chapter, link, link / "keep.png"):
                    with self.assertRaises(ValueError):
                        delete_manga_folder(target, root)
                    self.assertEqual(sentinel.read_bytes(), b"external")
                    self.assertEqual(local.read_bytes(), b"local")
            finally:
                self.assertTrue(link.parent.resolve().is_relative_to(root))
                link.rmdir()


class AtomicWriteTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows file sharing requires Windows")
    def test_json_and_cbz_wait_for_a_temporary_reader_lock(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            image = base / "1.png"
            image.write_bytes(b"image")
            for name in ("state.json", "chapter.cbz"):
                with self.subTest(name=name):
                    target = base / name
                    target.write_bytes(b"original")
                    reader = target.open("rb")
                    timer = threading.Timer(0.08, reader.close)
                    timer.start()
                    try:
                        if target.suffix == ".json":
                            save_json(target, {"updated": True})
                            self.assertEqual(load_json(target, {}), {"updated": True})
                        else:
                            create_cbz([image], target)
                            validate_cbz(target, [image])
                    finally:
                        timer.join()
                        reader.close()
                    self.assertEqual(list(base.glob("*.tmp")), [])

    def test_json_and_cbz_reach_the_disk_before_replacing_the_old_copy(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            image = base / "1.png"
            image.write_bytes(b"image")
            order = []
            with mock.patch("comic_core.os.fsync", side_effect=lambda fd: order.append("fsync")), \
                    mock.patch("comic_core.os.replace", side_effect=lambda *a: order.append("replace") or os.rename(*a)):
                save_json(base / "state.json", {"updated": True})
                create_cbz([image], base / "chapter.cbz")
            self.assertEqual(order, ["fsync", "replace", "fsync", "replace"])
            self.assertEqual(load_json(base / "state.json", {}), {"updated": True})
            validate_cbz(base / "chapter.cbz", [image])

    def test_replace_retries_are_bounded_and_keep_original_on_failure(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            target = base / "state.json"
            target.write_bytes(b"original")
            for winerror in (5, 32, 33, None):
                with self.subTest(winerror=winerror):
                    error = PermissionError("synthetic write failure")
                    if winerror is not None:
                        error.winerror = winerror
                    with mock.patch("comic_core.os.replace", side_effect=error) as replace, \
                            mock.patch("time.sleep") as sleep:
                        with self.assertRaises(PermissionError):
                            save_json(target, {"updated": True})
                    self.assertEqual(replace.call_count, 6 if winerror is not None else 1)
                    self.assertEqual(sleep.call_count, replace.call_count - 1)
                    self.assertLess(sum(call.args[0] for call in sleep.call_args_list), 1)
                    self.assertEqual(target.read_bytes(), b"original")
                    self.assertEqual(list(base.iterdir()), [target])


@unittest.skipUnless(os.name == "nt", "Windows junctions require Windows")
class CleanupJunctionTests(unittest.TestCase):
    def test_discovery_and_work_folder_junctions_preserve_external_data(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "root"
            external = base / "external"
            root.mkdir()
            (external / "mask").mkdir(parents=True)
            sentinel = external / "mask" / "keep.png"
            sentinel.write_bytes(b"keep")
            links = [root / "linked-series", root / "mask"]
            created = []
            try:
                for target, link in zip((external, external / "mask"), links):
                    CreateJunction(str(target), str(link))
                    created.append(link)

                folders, removed, errors = clear_work_folders(root)

                self.assertEqual((folders, removed), (1, 0))
                self.assertEqual(len(errors), 2)
                for link in links:
                    self.assertTrue(link.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)
                    self.assertTrue(any(str(link) in error for error in errors))
                self.assertEqual(sentinel.read_bytes(), b"keep")
            finally:
                for link in created:
                    self.assertTrue(link.parent.resolve().is_relative_to(root.resolve()))
                    link.rmdir()
                self.assertEqual(sentinel.read_bytes(), b"keep")

    def test_nested_junction_error_does_not_stop_normal_cleanup(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "root"
            external = base / "external"
            external.mkdir()
            sentinel = external / "keep.png"
            sentinel.write_bytes(b"keep")
            inpainted = root / "Chapter 1" / "inpainted"
            nested = inpainted / "nested"
            nested.mkdir(parents=True)
            link = nested / "external"
            (nested / "preserved.png").write_bytes(b"preserved")
            (inpainted / "remove.png").write_bytes(b"remove")
            mask = root / "Chapter 2" / "Mask"
            (mask / "nested").mkdir(parents=True)
            (mask / "nested" / "remove.png").write_bytes(b"remove")
            result = root / "Chapter 2" / "result"
            result.mkdir()
            (result / "keep.png").write_bytes(b"result")
            CreateJunction(str(external), str(link))
            try:
                output, state = base / 'Komga', {}
                for chapter in (inpainted.parent, mask.parent):
                    (chapter / '1.png').write_bytes(b'source')
                    (chapter / 'result').mkdir(exist_ok=True)
                    (chapter / 'result/1.png').write_bytes(b'translated')
                    export_chapter(chapter.parent, chapter, output, state)
                save_json(output / '.comic-sorting-state.json', state)
                folders, removed, errors = clear_work_folders(root, output)

                self.assertEqual((folders, removed), (2, 1))
                self.assertEqual(len(errors), 1)
                self.assertIn(str(link), errors[0])
                self.assertTrue(link.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)
                self.assertEqual(sentinel.read_bytes(), b"keep")
                self.assertEqual((nested / "preserved.png").read_bytes(), b"preserved")
                self.assertTrue((inpainted / "remove.png").exists())
                self.assertTrue(inpainted.is_dir())  # a failed child keeps its folder
                self.assertFalse(mask.exists())
                self.assertEqual((result / "keep.png").read_bytes(), b"result")
            finally:
                self.assertTrue(link.parent.resolve().is_relative_to(root.resolve()))
                link.rmdir()
                self.assertEqual(sentinel.read_bytes(), b"keep")


class ExportStateJournalTests(unittest.TestCase):
    def test_records_append_survive_a_torn_line_and_fold_back(self):
        import comic_core
        from comic_core import STATE_FILE, STATE_JOURNAL, load_export_state, save_export_record
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            save_json(root / STATE_FILE, {"A/1": {"fingerprint": "old"}, "A/2": {"fingerprint": "keep"}})
            state = load_export_state(root, strict=True)
            state["A/1"] = {"fingerprint": "new"}
            save_export_record(root, state, "A/1")
            with open(root / STATE_JOURNAL, "a", encoding="utf-8") as file:
                file.write('\n["A/3", {"finger')  # A crash in the middle of a write.
            state["A/4"] = {"fingerprint": "after crash"}
            save_export_record(root, state, "A/4")
            # The state file itself was not rewritten; the journal carries the changes.
            self.assertEqual(load_json(root / STATE_FILE, {})["A/1"], {"fingerprint": "old"})
            self.assertEqual(load_export_state(root, strict=True), {
                "A/1": {"fingerprint": "new"}, "A/2": {"fingerprint": "keep"}, "A/4": {"fingerprint": "after crash"}})
            with mock.patch.object(comic_core, "JOURNAL_LIMIT", 0):
                state["A/5"] = {"fingerprint": "fold"}
                save_export_record(root, state, "A/5")
            self.assertFalse((root / STATE_JOURNAL).exists())
            self.assertEqual(load_json(root / STATE_FILE, {}), state)


if __name__ == "__main__":
    unittest.main()
