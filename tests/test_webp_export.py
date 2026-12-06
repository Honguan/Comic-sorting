import io
import os
import tempfile
import unittest
import zipfile
from pathlib import Path

from PIL import Image

from comic_core import export_chapter, validate_cleanup_export


class WebpExportTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name)
        self.chapter = base / 'Mangas' / 'Series' / 'Chapter 1'
        self.output = base / 'Komga'
        (self.chapter / 'result').mkdir(parents=True)
        for name, mode in (('1.png', 'RGBA'), ('2.jpg', 'RGB'), ('3.png', 'P')):
            Image.new(mode, (40, 30), 120).save(self.chapter / name)
            Image.new(mode, (40, 30), 200).save(self.chapter / 'result' / name)

    def test_pages_become_webp_and_toggling_rebuilds_the_archive(self):
        state = {}
        action, archive = export_chapter(self.chapter.parent, self.chapter, self.output, state, webp=True)
        self.assertEqual(action, 'created')
        with zipfile.ZipFile(archive) as cbz:
            self.assertEqual(cbz.namelist(), ['1.webp', '2.webp', '3.webp'])
            for name in cbz.namelist():
                with Image.open(io.BytesIO(cbz.read(name))) as page:
                    self.assertEqual((page.format, page.size), ('WEBP', (40, 30)))
        self.assertTrue(state['Series/Chapter 1']['webp'])
        validate_cleanup_export(self.chapter, self.output, state)  # cleanup still trusts the WebP archive
        self.assertEqual(export_chapter(self.chapter.parent, self.chapter, self.output, state, webp=True)[0], 'skipped')
        self.assertEqual(export_chapter(self.chapter.parent, self.chapter, self.output, state)[0], 'updated')
        with zipfile.ZipFile(archive) as cbz:
            self.assertEqual(cbz.namelist(), ['1.png', '2.jpg', '3.png'])

    def test_stale_results_in_an_old_format_are_ignored(self):
        # An earlier run saved WebP results; the new run saved PNG. Only the newest copy is a page.
        for name in ('1', '2', '3'):
            stale = self.chapter / 'result' / f'{name}.webp'
            Image.new('RGB', (40, 30), 10).save(stale)
            os.utime(stale, (1, 1))
        action, archive = export_chapter(self.chapter.parent, self.chapter, self.output, {}, webp=True)
        self.assertEqual(action, 'created')
        with zipfile.ZipFile(archive) as cbz:
            self.assertEqual(cbz.namelist(), ['1.webp', '2.webp', '3.webp'])
            with Image.open(io.BytesIO(cbz.read('2.webp'))) as page:
                self.assertNotEqual(page.convert('RGB').getpixel((0, 0)), (10, 10, 10))

    def test_name_collision_after_conversion_is_rejected(self):
        Image.new('RGB', (10, 10)).save(self.chapter / 'result' / '1.jpg')
        Image.new('RGB', (10, 10)).save(self.chapter / '1.jpg')
        with self.assertRaisesRegex(ValueError, 'WebP'):
            export_chapter(self.chapter.parent, self.chapter, self.output, {}, webp=True)
        self.assertFalse((self.output / 'Series' / 'Chapter 1.cbz').exists())


if __name__ == '__main__':
    unittest.main()
