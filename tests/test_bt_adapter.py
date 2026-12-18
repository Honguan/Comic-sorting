import os
import tempfile
import unittest
from pathlib import Path

import bt_adapter
from comic_core import load_json, save_json


class BTAdapterTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()

    def test_comma_paths_reach_bt_through_a_stable_junction(self):
        plain = self.root / 'Chapter 1'
        plain.mkdir()
        self.assertEqual(bt_adapter.folder(plain), str(plain))
        chapter = self.root / 'Chapter 1, Part 2'
        chapter.mkdir()
        (chapter / '1.png').write_bytes(b'page')
        link = Path(bt_adapter.folder(chapter))
        self.addCleanup(lambda: os.rmdir(link) if link.exists() else None)
        self.assertNotIn(',', str(link))
        self.assertEqual(link.resolve(), chapter)
        self.assertEqual((link / '1.png').read_bytes(), b'page')
        self.assertEqual(bt_adapter.folder(chapter), str(link))  # Same name on every run.
        bt_adapter.release(chapter)
        self.assertFalse(os.path.lexists(link))
        self.assertTrue((chapter / '1.png').exists())  # Removing the link keeps the chapter.
        bt_adapter.release(chapter)  # Already gone: nothing to do.
        bt_adapter.release(plain)

    def test_release_without_a_chapter_removes_every_leftover_junction(self):
        from unittest import mock
        chapter = self.root / 'Chapter 1, Part 2'
        chapter.mkdir()
        (chapter / '1.png').write_bytes(b'page')
        temp = self.root / 'temp'
        temp.mkdir()
        with mock.patch('bt_adapter.tempfile.gettempdir', return_value=str(temp)):
            link = Path(bt_adapter.folder(chapter))
            stray = link.parent / 'not-a-link'
            stray.mkdir()
            bt_adapter.release()
        self.assertFalse(os.path.lexists(link))
        self.assertTrue(stray.is_dir())  # Only junctions are removed.
        self.assertTrue((chapter / '1.png').exists())

    def test_phase_config_changes_only_the_four_stage_flags(self):
        config = self.root / 'config.json'
        save_json(config, {'module': {'enable_translate': True, 'translator': 'demo'}, 'other': 1})
        for phase, prepare in (('prepare', True), ('translate', False)):
            with self.subTest(phase=phase):
                path = bt_adapter.phase_config(config, phase, self.root)
                self.addCleanup(path.unlink, missing_ok=True)
                self.assertEqual(path.parent, self.root)
                data = load_json(path, {})
                self.assertEqual(data['other'], 1)
                self.assertEqual(data['module']['translator'], 'demo')
                for flag in bt_adapter.PREPARE_FLAGS:
                    self.assertIs(data['module'][flag], prepare)
                self.assertIs(data['module']['enable_translate'], not prepare)
                self.assertEqual(bt_adapter.stages(path)['Translation'], not prepare)
        self.assertEqual(load_json(config, {})['module'], {'enable_translate': True, 'translator': 'demo'})
        self.assertTrue(all(bt_adapter.stages(config).values()))  # BT treats missing flags as on.

    def test_preprocessed_needs_an_inpainted_image_for_every_page(self):
        sources = [self.root / '1.png', self.root / '2.jpg']
        self.assertFalse(bt_adapter.preprocessed(self.root, []))
        self.assertFalse(bt_adapter.preprocessed(self.root, sources))
        (self.root / 'inpainted').mkdir()
        (self.root / 'inpainted/1.png').write_bytes(b'x')
        self.assertFalse(bt_adapter.preprocessed(self.root, sources))
        (self.root / 'inpainted/2.jxl').write_bytes(b'x')
        self.assertTrue(bt_adapter.preprocessed(self.root, sources))

    def test_error_lines_skip_only_known_recoverable_messages(self):
        for line in ('[ERROR  ] module_manager:run:1 - boom', 'ERROR something', 'Traceback (most recent call last):',
                     "[ERROR  ] logger:setup_logging:113 - [WinError 5] denied: 'D:/logs/old.log'"):
            self.assertTrue(bt_adapter.is_error(line), line)
        for line in ("[ERROR  ] logger:setup_logging:113 - [WinError 32] in use: 'D:/logs/old.log'",
                     '[ERROR  ] trans_llm:_translate:1253 - Failed to parse matching translation count for prompt:',
                     '[INFO ] module_manager:run:1 - fine', 'Translation: 100%'):
            self.assertFalse(bt_adapter.is_error(line), line)


if __name__ == '__main__':
    unittest.main()
