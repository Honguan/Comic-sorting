import base64
import hashlib
import json
import os
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, quote, unquote, urlsplit

from gcs_client import GcsClient, UploadError, run, upload_verified, validate_settings


def md5(data):
    return base64.b64encode(hashlib.md5(data).digest()).decode('ascii')


class FakeGcs(BaseHTTPRequestHandler):
    """Minimal JSON API: list, resumable init and PUT. corrupt=True returns a wrong md5Hash."""
    objects, uploads, corrupt, fail_names, types, drops, fail_status = {}, [], False, set(), {}, 0, 503

    def reply(self, status, body=b'', headers=()):
        self.send_response(status)
        for key, value in headers:
            self.send_header(key, value)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        assert self.headers['Authorization'] == 'Bearer tok'
        url = urlsplit(self.path)
        if url.path != '/storage/v1/b/example-bucket/o':
            return self.reply(404, b'{"error":{"message":"The specified bucket does not exist."}}')
        prefix = parse_qs(url.query).get('prefix', [''])[0]
        items = [dict(name=n, size=str(len(d)), md5Hash=md5(d)) for n, d in self.objects.items() if n.startswith(prefix)]
        self.reply(200, json.dumps(dict(items=items)).encode())

    def do_POST(self):
        meta = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        assert meta['storageClass'] == 'STANDARD'
        FakeGcs.types[meta['name']] = meta['contentType']
        self.reply(200, headers=[('Location', f'http://127.0.0.1:{self.server.server_port}/session/{quote(meta["name"])}')])

    def do_PUT(self):
        name = unquote(self.path.removeprefix('/session/'))
        data = self.rfile.read(int(self.headers['Content-Length']))
        if FakeGcs.drops:
            FakeGcs.drops -= 1
            self.close_connection = True
            return  # Hang up without an answer, like the SSL EOF seen in the queue log.
        if name in self.fail_names:
            return self.reply(self.fail_status, b'{"error":{"message":"backend error"}}')
        self.uploads.append(name)
        self.objects[name] = data
        self.reply(200, json.dumps(dict(name=name, size=str(len(data)),
                                        md5Hash=md5(b'x' if self.corrupt else data))).encode())

    def log_message(self, *_args):
        pass


class GcsUploadTests(unittest.TestCase):
    def setUp(self):
        FakeGcs.objects, FakeGcs.uploads, FakeGcs.corrupt, FakeGcs.fail_names, FakeGcs.types = {}, [], False, set(), {}
        FakeGcs.drops, FakeGcs.fail_status = 0, 503
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), FakeGcs)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.client = GcsClient(lambda refresh=False: 'tok', f'http://127.0.0.1:{self.server.server_port}')
        self.temp = tempfile.TemporaryDirectory()
        self.source = Path(self.temp.name) / 'Komga'
        self.old = time.time() - 3600
        self.files = {}
        for rel, data in (('作品 A/第1話.cbz', b'cbz-a1'), ('作品 A/series.json', b'{}'),
                          ('作品 B/第1話.cbz', b'cbz-b1')):
            self.write(rel, data, self.old)
        self.write('作品 B/第2話.cbz', b'still exporting', time.time())
        self.write('.comic-sorting-state.json', b'{}', self.old)  # export records stay local
        self.write('.cache/old.cbz.tmp', b'partial', self.old)
        self.log = []

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.temp.cleanup()

    def write(self, rel, data, mtime):
        path = self.source / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        os.utime(path, (mtime, mtime))
        self.files[rel] = data

    def run_upload(self, dry_run=False, delete=True, prefix=''):
        config = validate_settings(dict(bucket='example-bucket', prefix=prefix, source=str(self.source), delete=delete))
        return run(config, self.client, dry_run, threading.Event(), lambda kind, *v: self.log.append((kind, *v)))

    def test_uploads_verified_files_deletes_them_and_keeps_recent_ones(self):
        FakeGcs.objects['作品 A/series.json'] = b'{}'  # identical: skipped but still verified
        FakeGcs.objects['作品 B/第1話.cbz'] = b'old!!!'  # same size, different hash: overwritten
        summary = self.run_upload()
        self.assertEqual(summary['failed'], 0)
        self.assertEqual((summary['uploaded'], summary['same'], summary['deleted'], summary['recent']), (2, 1, 3, 1))
        self.assertEqual(sorted(FakeGcs.uploads), ['作品 A/第1話.cbz', '作品 B/第1話.cbz'])
        self.assertEqual(FakeGcs.objects['作品 B/第1話.cbz'], b'cbz-b1')
        self.assertFalse((self.source / '作品 A').exists())  # emptied folder removed
        self.assertEqual(sorted(p.name for p in self.source.rglob('*') if p.is_file()),
                         ['.comic-sorting-state.json', 'old.cbz.tmp', '第2話.cbz'])
        self.assertFalse(any(name.startswith('.') for name in FakeGcs.objects))
        self.assertTrue(self.source.is_dir())

    def test_uploads_declare_content_type(self):
        for rel, expected in (('作品 A/第1話.cbz', 'image/cbz'),
                              ('作品 A/series.json', 'application/json')):
            path = self.source / rel
            self.client.upload('example-bucket', rel, path, path.stat().st_size, threading.Event())
            self.assertEqual(FakeGcs.types[rel], expected)

    def test_selected_files_upload_alone_and_still_wait_when_recent(self):
        config = validate_settings(dict(bucket='example-bucket', prefix='', source=str(self.source), delete=True))
        summary = run(config, self.client, False, threading.Event(), lambda kind, *v: self.log.append((kind, *v)),
                      only={'作品 B/第1話.cbz', '作品 B/第2話.cbz'})
        self.assertEqual((summary['total'], summary['uploaded'], summary['deleted'], summary['recent']), (1, 1, 1, 1))
        self.assertEqual(FakeGcs.uploads, ['作品 B/第1話.cbz'])
        self.assertTrue((self.source / '作品 A/第1話.cbz').exists())
        self.assertTrue((self.source / '作品 B/第2話.cbz').exists())

    def test_hash_mismatch_or_server_error_keeps_local_files(self):
        FakeGcs.corrupt = True
        summary = self.run_upload()
        self.assertEqual((summary['failed'], summary['deleted']), (3, 0))
        self.assertEqual(len([p for p in self.source.rglob('*') if p.is_file()]), 6)
        FakeGcs.objects, FakeGcs.corrupt, FakeGcs.fail_names = {}, False, {'作品 A/第1話.cbz'}
        with mock.patch('gcs_client.UPLOAD_RETRY_DELAYS', (0, 0)):
            summary = self.run_upload()
        self.assertEqual((summary['failed'], summary['deleted']), (1, 2))
        self.assertTrue((self.source / '作品 A/第1話.cbz').exists())
        self.assertTrue(any('503' in entry[1] for entry in self.log if entry[0] == 'log'))

    def test_manual_upload_retries_a_dropped_connection(self):
        FakeGcs.drops = 1
        with mock.patch('gcs_client.UPLOAD_RETRY_DELAYS', (0, 0)):
            summary = self.run_upload()
        self.assertEqual((summary['failed'], summary['uploaded'], FakeGcs.drops), (0, 3, 0))

    def test_queue_upload_retries_dropped_connections_and_temporary_errors_only(self):
        config = dict(bucket='example-bucket')
        path = self.source / '作品 A/第1話.cbz'
        with mock.patch('gcs_client.UPLOAD_RETRY_DELAYS', (0, 0)):
            FakeGcs.drops = 2
            upload_verified(config, path, 'a.cbz', threading.Event(), self.client)
            self.assertEqual((FakeGcs.uploads, FakeGcs.objects['a.cbz']), (['a.cbz'], b'cbz-a1'))
            FakeGcs.drops = 3
            with self.assertRaisesRegex(UploadError, '網路連線失敗'):
                upload_verified(config, path, 'b.cbz', threading.Event(), self.client)
            self.assertEqual(FakeGcs.drops, 0)  # One try plus two retries, then give up.
            FakeGcs.fail_names = {'c.cbz'}
            for status, tries in ((503, 3), (429, 3), (403, 1)):
                FakeGcs.fail_status = status
                with mock.patch.object(self.client, 'upload', wraps=self.client.upload) as upload:
                    with self.assertRaisesRegex(UploadError, str(status)):
                        upload_verified(config, path, 'c.cbz', threading.Event(), self.client)
                    self.assertEqual(upload.call_count, tries)
            stop = mock.Mock(is_set=lambda: False, wait=lambda delay: True)  # Stop pressed during the wait.
            FakeGcs.drops = 1
            with self.assertRaisesRegex(UploadError, '網路連線失敗'):
                upload_verified(config, path, 'd.cbz', stop, self.client)  # Stop skips the retry wait.
            self.assertNotIn('d.cbz', FakeGcs.objects)

    def test_dry_run_changes_nothing_and_survives_missing_bucket(self):
        self.client.api = self.client.api + '/missing'
        summary = self.run_upload(dry_run=True, prefix='library/')
        self.assertEqual((summary['uploaded'], summary['deleted']), (3, 0))
        self.assertEqual(FakeGcs.uploads, [])
        self.assertEqual(len([p for p in self.source.rglob('*') if p.is_file()]), 6)
        lines = [entry[1] for entry in self.log if entry[0] == 'log']
        self.assertTrue(any('HTTP 404' in line for line in lines))
        self.assertTrue(any('library/作品 A/第1話.cbz' in line for line in lines))

    def test_real_upload_reports_missing_bucket(self):
        self.client.api = self.client.api + '/missing'
        with self.assertRaisesRegex(Exception, 'HTTP 404'):
            self.run_upload()

    def test_upload_keeps_local_file_without_delete_option(self):
        summary = self.run_upload(delete=False, prefix='lib')
        self.assertEqual((summary['uploaded'], summary['deleted']), (3, 0))
        self.assertIn('lib/作品 A/第1話.cbz', FakeGcs.objects)
        self.assertEqual(len([p for p in self.source.rglob('*') if p.is_file()]), 6)

    def test_settings_validation(self):
        with self.assertRaisesRegex(ValueError, '請先填寫 Bucket 名稱'):
            validate_settings(dict(bucket=' ', prefix='', source=str(self.source)))
        for bucket, prefix in (('Manga', ''), ('example-bucket', '../x'), ('example-bucket', 'a\\b'), ('example-bucket', 'a//b')):
            with self.subTest(bucket=bucket, prefix=prefix), self.assertRaises(ValueError):
                validate_settings(dict(bucket=bucket, prefix=prefix, source=str(self.source)))
        with self.assertRaises(ValueError):
            validate_settings(dict(bucket='example-bucket', prefix='', source=str(self.source / 'none')))
        self.assertEqual(validate_settings(dict(bucket='example-bucket', prefix='/a/b/', source=str(self.source)))['prefix'], 'a/b')


if __name__ == '__main__':
    unittest.main()
