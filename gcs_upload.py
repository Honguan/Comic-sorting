"""Upload the Komga library to a private GCS bucket; local files are deleted only after an MD5 match."""
import base64
import hashlib
import json
import os
import queue
import re
import shutil
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, build_opener
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from app_logging import log_path, logger, redact
from ntfy_notifications import NoRedirect
from ui_theme import px

API = 'https://storage.googleapis.com'
STALE_SECONDS = 30 * 60  # BallonsTranslator may still be writing newer CBZ files.
TOKEN_SECONDS = 45 * 60  # gcloud access tokens last about an hour.


class UploadError(Exception):
    pass


class Cancelled(Exception):
    pass


def validate_settings(settings):
    bucket = str(settings.get('bucket', '')).strip()
    if not re.fullmatch(r'[a-z0-9][a-z0-9._-]{1,220}[a-z0-9]', bucket) or '..' in bucket:
        raise ValueError('Bucket 名稱只能包含小寫英文字母、數字、點、底線或連字號')
    prefix = str(settings.get('prefix', '')).strip().strip('/')
    if prefix and ('\\' in prefix or any(part in ('', '.', '..') for part in prefix.split('/'))):
        raise ValueError('前綴不可包含反斜線、空白段落或 ..')
    source = Path(str(settings.get('source', '')).strip())
    if not str(source).strip() or not source.is_dir():
        raise ValueError('本機來源資料夾不存在')
    return dict(bucket=bucket, prefix=prefix, source=source, delete=settings.get('delete') is True)


def find_gcloud():
    found = shutil.which('gcloud')
    if found:
        return found
    candidate = Path(os.environ.get('LOCALAPPDATA', '')) / 'Google/Cloud SDK/google-cloud-sdk/bin/gcloud.cmd'
    return str(candidate) if candidate.is_file() else None


class GcloudToken:
    """Borrow the signed-in gcloud account's short-lived token; nothing is written to disk."""

    def __init__(self):
        self.token, self.created = None, 0

    def __call__(self, refresh=False):
        if self.token and not refresh and time.monotonic() - self.created < TOKEN_SECONDS:
            return self.token
        gcloud = find_gcloud()
        if not gcloud:
            raise UploadError('找不到 gcloud CLI；請安裝 Google Cloud SDK 並執行 gcloud auth login')
        try:
            result = subprocess.run([gcloud, 'auth', 'print-access-token'], capture_output=True, text=True,
                                    timeout=60, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        except (OSError, subprocess.TimeoutExpired) as error:
            raise UploadError('無法執行 gcloud：{0}'.format(error)) from error
        token = result.stdout.strip().splitlines()[-1] if result.stdout.strip() else ''
        if result.returncode or not token:
            raise UploadError('gcloud 授權失敗，請執行 gcloud auth login：{0}'.format(redact(result.stderr.strip()[-300:])))
        self.token, self.created = token, time.monotonic()
        return token


class HashingReader:
    def __init__(self, file, stop):
        self.file, self.stop, self.md5 = file, stop, hashlib.md5()

    def read(self, size=-1):
        if self.stop.is_set():
            raise Cancelled()
        data = self.file.read(size)
        self.md5.update(data)
        return data


def md5_base64(path, stop):
    digest = hashlib.md5()
    with open(path, 'rb') as file:
        for block in iter(lambda: file.read(1 << 20), b''):
            if stop.is_set():
                raise Cancelled()
            digest.update(block)
    return base64.b64encode(digest.digest()).decode('ascii')


CONTENT_TYPES = {'.cbz': 'application/vnd.comicbook+zip', '.json': 'application/json'}


class GcsClient:
    def __init__(self, token, api=API):
        self.token, self.api, self.opener = token, api.rstrip('/'), build_opener(NoRedirect())

    def call(self, method, url, data=None, headers=None, timeout=60):
        for attempt in range(2):
            request = Request(url, data=data, method=method,
                              headers=dict(headers or {}, Authorization='Bearer ' + self.token(attempt > 0)))
            try:
                with self.opener.open(request, timeout=timeout) as response:
                    return response.headers, response.read()
            except HTTPError as error:
                body = error.read(4096)
                error.close()
                if error.code == 401 and attempt == 0 and not hasattr(data, 'read'):
                    continue  # Token expired: refresh once, unless a file stream was already consumed.
                try:
                    detail = json.loads(body)['error']['message']
                except (ValueError, KeyError, TypeError):
                    detail = body.decode('utf-8', 'replace')[:200]
                hint = {401: '授權失效', 403: '帳號沒有此 bucket 的權限',
                        404: '找不到 bucket 或物件'}.get(error.code, '')
                raise UploadError(f'HTTP {error.code} {hint} {redact(detail)}'.strip()) from error
            except (TimeoutError, URLError, OSError) as error:
                raise UploadError('網路連線失敗：{0}'.format(error)) from error

    def list(self, bucket, prefix):
        objects, page = {}, None
        while True:
            query = dict(prefix=prefix + '/' if prefix else '', fields='items(name,size,md5Hash),nextPageToken')
            if page:
                query['pageToken'] = page
            _, body = self.call('GET', f'{self.api}/storage/v1/b/{quote(bucket, safe="")}/o?{urlencode(query)}')
            result = json.loads(body)
            for item in result.get('items', []):
                objects[item['name']] = dict(size=int(item['size']), md5=item.get('md5Hash'))
            page = result.get('nextPageToken')
            if not page:
                return objects

    def upload(self, bucket, name, path, size, stop):
        content_type = CONTENT_TYPES.get(Path(name).suffix.lower(), 'application/octet-stream')
        metadata = json.dumps(dict(name=name, storageClass='STANDARD', contentType=content_type)).encode('utf-8')
        headers, _ = self.call(
            'POST', f'{self.api}/upload/storage/v1/b/{quote(bucket, safe="")}/o?uploadType=resumable', metadata,
            {'Content-Type': 'application/json; charset=UTF-8', 'X-Upload-Content-Length': str(size)})
        session = headers.get('Location')
        if not session:
            raise UploadError('雲端未回傳上傳工作階段')
        with open(path, 'rb') as file:
            reader = HashingReader(file, stop)
            _, body = self.call('PUT', session, reader, {'Content-Length': str(size)}, timeout=120)
        return base64.b64encode(reader.md5.digest()).decode('ascii'), json.loads(body)


_token = GcloudToken()  # One cached gcloud token for queue uploads.


def upload_verified(config, path, name, stop, client=None):
    """Upload one finished file and raise unless the cloud copy's MD5 and size match."""
    size = path.stat().st_size
    sent, result = (client or GcsClient(_token)).upload(config['bucket'], name, path, size, stop)
    if result.get('md5Hash') != sent or int(result.get('size', -1)) != size:
        raise UploadError('上傳後 MD5 或大小與雲端不一致')


def object_name(prefix, relative):
    return (prefix + '/' if prefix else '') + relative.as_posix()


def library_files(source):
    # Dot files are app bookkeeping (export state, temp archives) and must stay local.
    return sorted(p for p in source.rglob('*') if p.is_file()
                  and not any(part.startswith('.') for part in p.relative_to(source).parts))


def scan(source, now, only=None):
    """Split files into ready and recently modified; only limits it to these relative POSIX paths."""
    ready, recent = [], 0
    for path in library_files(source):
        if only is not None and path.relative_to(source).as_posix() not in only:
            continue
        stat = path.stat()
        if now - stat.st_mtime < STALE_SECONDS:
            recent += 1
        else:
            ready.append((path, stat))
    return ready, recent


def remove_empty_parents(paths, source):
    removed = 0
    for folder in sorted({p.parent for p in paths}, key=lambda p: len(p.parts), reverse=True):
        while folder != source and source in folder.parents:
            try:
                folder.rmdir()  # Fails, and stops the climb, when the folder still has files.
            except OSError:
                break
            removed += 1
            folder = folder.parent
    return removed


def run(config, client, dry_run, stop, report, now=None, only=None):
    """Upload ready files; report(kind, *values) receives 'log' and 'progress' events."""
    source, bucket, prefix = config['source'], config['bucket'], config['prefix']
    files, recent = scan(source, time.time() if now is None else now, only)
    summary = dict(total=len(files), recent=recent, uploaded=0, same=0, deleted=0, kept=0, failed=0, folders=0)
    report('log', '{0} 個檔案可處理，{1} 個 30 分鐘內有修改，暫不上傳'.format(len(files), recent))
    try:
        remote = client.list(bucket, prefix)
    except UploadError as error:
        if not dry_run:
            raise
        remote = {}
        report('log', '試跑：無法讀取雲端清單（{0}），假設全部需要上傳'.format(error))
    deleted = []
    for index, (path, stat) in enumerate(files, 1):
        if stop.is_set():
            report('log', '已停止')
            break
        name = object_name(prefix, path.relative_to(source))
        try:
            existing = remote.get(name)
            same = (existing and existing['size'] == stat.st_size and existing['md5']
                    and md5_base64(path, stop) == existing['md5'])
            if dry_run:
                action = '雲端已相同，略過上傳' if same else '會上傳'
                report('log', f'{action}{"並刪除本機檔案" if config["delete"] else ""}: {name}')
                summary['same' if same else 'uploaded'] += 1
            else:
                if same:
                    summary['same'] += 1
                    report('log', '雲端已相同，略過上傳：{0}'.format(name))
                else:
                    sent, result = client.upload(bucket, name, path, stat.st_size, stop)
                    if result.get('md5Hash') != sent or int(result.get('size', -1)) != stat.st_size:
                        raise UploadError('上傳後 MD5 或大小與雲端不一致')
                    summary['uploaded'] += 1
                    report('log', '已上傳並驗證：{0}'.format(name))
                if config['delete']:
                    after = path.stat()
                    if (after.st_size, after.st_mtime_ns) != (stat.st_size, stat.st_mtime_ns):
                        summary['kept'] += 1
                        report('log', '上傳期間檔案有變更，保留本機檔案：{0}'.format(name))
                    else:
                        path.unlink()
                        deleted.append(path)
                        summary['deleted'] += 1
        except Cancelled:
            report('log', '已停止')
            break
        except (UploadError, OSError, ValueError) as error:
            summary['failed'] += 1
            report('log', '失敗，保留本機檔案，下次重試：{0}：{1}'.format(name, error))
        report('progress', index, len(files))
    summary['folders'] = remove_empty_parents(deleted, source)
    return summary


class GcsUploadPanel:
    def __init__(self, app, parent, settings, settings_parent):
        """Settings go in settings_parent (the Settings tab); the file list and uploads stay in parent."""
        self.app = app
        self.bucket = tk.StringVar(value=settings.get('gcs_bucket', 'manga-komga'))
        self.prefix = tk.StringVar(value=settings.get('gcs_prefix', ''))
        self.source = tk.StringVar(value=settings.get('gcs_source', 'D:\\Komga'))
        self.delete = tk.BooleanVar(value=settings.get('gcs_delete_after') is not False)
        self.auto = tk.BooleanVar(value=settings.get('gcs_auto_upload') is True)
        self.status = tk.StringVar(value='尚未上傳')
        self.events = queue.Queue()
        self.stop = threading.Event()
        self.worker = None
        self.settings_box = form = ttk.LabelFrame(settings_parent, text='GCS 雲端上傳', padding=px(8))
        form.pack(fill='x', padx=px(8), pady=px(8))
        for text, variable in (('Bucket 名稱', self.bucket), ('前綴（選填）', self.prefix),
                               ('本機來源資料夾', self.source)):
            row = ttk.Frame(form)
            row.pack(fill='x', pady=px(2))
            ttk.Label(row, text=text, width=14).pack(side='left')
            ttk.Entry(row, textvariable=variable).pack(side='left', fill='x', expand=True)
            if variable is self.source:
                ttk.Button(row, text='瀏覽', command=self.browse).pack(side='left', padx=px(6, 0))
        ttk.Checkbutton(form, text='上傳並驗證成功後刪除本機檔案', variable=self.delete,
                        command=self.save).pack(anchor='w', pady=px(2))
        ttk.Checkbutton(form, text='佇列匯出後立即上傳，驗證成功才清理快取與 result', variable=self.auto,
                        command=self.save).pack(anchor='w', pady=px(2))
        save_button = ttk.Button(form, text='儲存設定', command=self.save)
        save_button.pack(anchor='w', pady=px(4, 0))
        box = ttk.LabelFrame(parent, text='雲端上傳（Google Cloud Storage）', padding=px(8))
        box.pack(fill='both', expand=True, padx=px(10), pady=px(6))
        ttk.Label(box, text='Bucket、來源資料夾等設定在主視窗「設定」分頁。', style='Muted.TLabel').pack(anchor='w')
        files = ttk.Frame(box)
        files.pack(fill='both', expand=True, pady=px(4, 0))
        self.files = ttk.Treeview(files, columns=('size', 'status'), height=8, selectmode='extended')
        self.files.heading('#0', text='檔案')
        self.files.heading('size', text='大小')
        self.files.heading('status', text='狀態')
        self.files.column('size', width=px(90), stretch=False, anchor='e')
        self.files.column('status', width=px(170), stretch=False)
        scroll = ttk.Scrollbar(files, orient='vertical', command=self.files.yview)
        self.files.configure(yscrollcommand=scroll.set)
        self.files.pack(side='left', fill='both', expand=True)
        scroll.pack(side='left', fill='y')
        self.files.bind('<<TreeviewSelect>>', lambda _event: self.update_buttons())
        row = ttk.Frame(box)
        row.pack(fill='x', pady=px(4))
        self.buttons = [save_button, ttk.Button(row, text='重新整理清單', command=self.refresh),
                        ttk.Button(row, text='試跑（不上傳）', command=lambda: self.start(True, self.selected())),
                        ttk.Button(row, text='上傳選取', command=lambda: self.start(False, self.selected())),
                        ttk.Button(row, text='全部上傳', command=lambda: self.start(False))]
        self.upload_selected_button = self.buttons[3]
        for button in self.buttons[1:]:
            button.pack(side='left', padx=px(0, 6))
        self.stop_button = ttk.Button(row, text='停止', command=self.stop.set, state='disabled')
        self.stop_button.pack(side='left')
        self.update_buttons()
        self.progress = ttk.Progressbar(box, mode='determinate')
        self.progress.pack(fill='x', pady=px(4))
        ttk.Label(box, textvariable=self.status, wraplength=px(720)).pack(anchor='w')
        self.log = tk.Text(box, height=4, wrap='none', state='disabled')
        self.log.pack(fill='both', expand=True, pady=px(4, 0))
        app.root.bind('<Destroy>', lambda event: event.widget is app.root and self.stop.set(), add='+')

    def settings(self):
        return dict(gcs_bucket=self.bucket.get().strip(), gcs_prefix=self.prefix.get().strip(),
                    gcs_source=self.source.get().strip(), gcs_delete_after=self.delete.get(),
                    gcs_auto_upload=self.auto.get())

    def queue_config(self, komga_path):
        """Upload settings for the queue, or None when automatic upload is off."""
        if not self.auto.get():
            return None
        config = validate_settings(dict(bucket=self.bucket.get(), prefix=self.prefix.get(),
                                        source=komga_path, delete=self.delete.get()))
        return dict(bucket=config['bucket'], prefix=config['prefix'], delete=config['delete'])

    def browse(self):
        folder = filedialog.askdirectory(initialdir=self.source.get() or None)
        if folder:
            self.source.set(str(Path(folder)))
            self.save()
            self.refresh()

    def refresh(self):
        """List the source folder's uploadable files; item ids are relative POSIX paths."""
        self.files.delete(*self.files.get_children())
        source = Path(self.source.get().strip())
        try:
            paths = library_files(source) if source.is_dir() else []
            now = time.time()
            for path in paths:
                stat = path.stat()
                relative = path.relative_to(source).as_posix()
                status = '30 分鐘內修改，暫不上傳' if now - stat.st_mtime < STALE_SECONDS else '可上傳'
                self.files.insert('', 'end', iid=relative, text=relative,
                                  values=(f'{stat.st_size / 1048576:,.1f} MB', status))
        except OSError as error:
            self.status.set('GCS_SCAN: ' + str(error))
        self.update_buttons()

    def selected(self):
        """Selected relative paths, or None (every file) when nothing is selected."""
        return set(self.files.selection()) or None

    def update_buttons(self):
        busy = bool(self.worker and self.worker.is_alive())
        for button in self.buttons:
            button.configure(state='disabled' if busy else 'normal')
        if not busy and not self.files.selection():
            self.upload_selected_button.configure(state='disabled')

    def save(self):
        if self.app.save_settings():
            self.status.set('雲端上傳設定已儲存')
            return True
        return False

    def start(self, dry_run, only=None):
        if self.worker and self.worker.is_alive():
            return
        try:
            config = validate_settings(dict(bucket=self.bucket.get(), prefix=self.prefix.get(),
                                            source=self.source.get(), delete=self.delete.get()))
        except ValueError as error:
            self.status.set('GCS_CONFIG: ' + str(error))
            return
        if not self.save():
            return
        scope = '全部檔案' if only is None else '選取的 {0} 個檔案'.format(len(only))
        if not dry_run and config['delete'] and not messagebox.askyesno(
                '雲端上傳', '{0}：上傳並驗證 MD5 一致後，會刪除本機檔案（雲端檔案不會被刪除）。繼續？'.format(scope)):
            return
        self.stop.clear()
        self.log.configure(state='normal')
        self.log.delete('1.0', 'end')
        self.log.configure(state='disabled')
        self.progress.configure(value=0, maximum=1)
        for button in self.buttons:
            button.configure(state='disabled')
        self.stop_button.configure(state='normal')
        self.status.set('試跑中…' if dry_run else '上傳中…')
        self.worker = threading.Thread(target=self.work, args=(config, dry_run, only), daemon=True)
        self.worker.start()
        self.app.root.after(100, self.poll)

    def work(self, config, dry_run, only=None):
        path = log_path().with_name('gcs-upload.log')
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, 'a', encoding='utf-8') as log_file:
                def report(kind, *values):
                    if kind == 'log':
                        log_file.write(f'{datetime.now():%Y-%m-%d %H:%M:%S} {values[0]}\n')
                        log_file.flush()
                    self.events.put((kind, *values))
                report('log', f'{"dry-run" if dry_run else "upload"} gs://{config["bucket"]}/{config["prefix"]} <- {config["source"]}')
                summary = run(config, GcsClient(GcloudToken()), dry_run, self.stop, report, only=only)
                report('log', 'summary ' + json.dumps(summary))
            logger.info('gcs_upload_done dry_run=%s %s', dry_run, summary)
            self.events.put(('done', summary, dry_run, path))
        except Exception as error:
            logger.warning('gcs_upload_failed error=%s', redact(error))
            self.events.put(('error', redact(error), path))

    def poll(self):
        while True:
            try:
                kind, *values = self.events.get_nowait()
            except queue.Empty:
                break
            if kind == 'log':
                self.log.configure(state='normal')
                self.log.insert('end', values[0] + '\n')
                self.log.see('end')
                self.log.configure(state='disabled')
            elif kind == 'progress':
                self.progress.configure(value=values[0], maximum=max(values[1], 1))
            else:
                if kind == 'done':
                    s, dry_run, path = values
                    text = ('試跑完成：會上傳 {0}、已相同 {1}；紀錄：{2}'.format(s['uploaded'], s['same'], path) if dry_run else
                            '上傳完成：上傳 {0}、已相同 {1}、刪除 {2}、失敗 {3}；紀錄：{4}'.format(
                                s['uploaded'], s['same'], s['deleted'], s['failed'], path))
                else:
                    text = 'GCS_ERROR: ' + '上傳中止：{0}；紀錄：{1}'.format(*values)
                self.status.set(text)
                self.worker = None
                self.stop_button.configure(state='disabled')
                self.refresh()
                return
        self.app.root.after(100, self.poll)
