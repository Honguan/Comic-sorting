"""Settings form and upload window for the GCS library upload."""
import json
import queue
import threading
import time
from datetime import datetime
from pathlib import Path
import tkinter as tk
from tkinter import messagebox, ttk

from app_logging import log_path, logger, redact
from gcs_client import STALE_SECONDS, GcloudToken, GcsClient, library_files, run, validate_settings
from ui_theme import px


class GcsUploadPanel:
    def __init__(self, root, parent, settings, settings_parent, source, save):
        """Settings go in settings_parent (the Settings tab); the file list and uploads stay in parent.

        source() returns the Komga output folder; save() persists all settings and returns success."""
        self.root, self.source, self.save_settings = root, source, save
        self.bucket = tk.StringVar(value=settings.get('gcs_bucket', 'manga-komga'))
        self.prefix = tk.StringVar(value=settings.get('gcs_prefix', ''))
        self.delete = tk.BooleanVar(value=settings.get('gcs_delete_after') is not False)
        self.auto = tk.BooleanVar(value=settings.get('gcs_auto_upload') is True)
        self.status = tk.StringVar(value='尚未上傳')
        self.events = queue.Queue()
        self.listings = queue.Queue()
        self.listing_generation = 0
        self.stop = threading.Event()
        self.worker = None
        self.settings_box = form = ttk.LabelFrame(settings_parent, text='GCS 雲端上傳', padding=px(8))
        form.pack(fill='x', padx=px(8), pady=px(8))
        for text, variable in (('Bucket 名稱', self.bucket), ('前綴（選填）', self.prefix)):
            row = ttk.Frame(form)
            row.pack(fill='x', pady=px(2))
            ttk.Label(row, text=text, width=14).pack(side='left')
            entry = ttk.Entry(row, textvariable=variable)
            entry.pack(side='left', fill='x', expand=True)
            entry.bind('<FocusOut>', lambda _event: self.save())
        ttk.Label(form, text='上傳來源為 Komga 輸出路徑；佇列是否上傳由上方「處理步驟」的「上傳 GCS」決定。',
                  style='Muted.TLabel').pack(anchor='w', pady=px(2))
        ttk.Checkbutton(form, text='上傳並驗證成功後刪除本機檔案', variable=self.delete,
                        command=self.save).pack(anchor='w', pady=px(2))
        box = ttk.LabelFrame(parent, text='雲端上傳（Google Cloud Storage）', padding=px(8))
        box.pack(fill='both', expand=True, padx=px(10), pady=px(6))
        ttk.Label(box, text='上傳 Komga 輸出路徑內的檔案；Bucket 等設定在主視窗「設定」分頁。', style='Muted.TLabel').pack(anchor='w')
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
        self.buttons = [ttk.Button(row, text='重新整理清單', command=self.refresh),
                        ttk.Button(row, text='試跑（不上傳）', command=lambda: self.start(True, self.selected())),
                        ttk.Button(row, text='上傳選取', command=lambda: self.start(False, self.selected())),
                        ttk.Button(row, text='全部上傳', command=lambda: self.start(False))]
        self.upload_selected_button = self.buttons[2]
        for button in self.buttons:
            button.pack(side='left', padx=px(0, 6))
        self.stop_button = ttk.Button(row, text='停止', command=self.stop.set, state='disabled')
        self.stop_button.pack(side='left')
        self.update_buttons()
        self.progress = ttk.Progressbar(box, mode='determinate')
        self.progress.pack(fill='x', pady=px(4))
        ttk.Label(box, textvariable=self.status, wraplength=px(720)).pack(anchor='w')
        self.log = tk.Text(box, height=4, wrap='none', state='disabled')
        self.log.pack(fill='both', expand=True, pady=px(4, 0))
        root.bind('<Destroy>', lambda event: event.widget is root and self.stop.set(), add='+')

    def settings(self):
        return dict(gcs_bucket=self.bucket.get().strip(), gcs_prefix=self.prefix.get().strip(),
                    gcs_delete_after=self.delete.get(),
                    gcs_auto_upload=self.auto.get())

    def queue_config(self):
        """Upload settings for the queue, or None when automatic upload is off."""
        if not self.auto.get():
            return None
        config = validate_settings(dict(bucket=self.bucket.get(), prefix=self.prefix.get(),
                                        source=self.source(), delete=self.delete.get()))
        return dict(bucket=config['bucket'], prefix=config['prefix'], delete=config['delete'])

    def refresh(self):
        """List the Komga folder in a thread so a large library never freezes the window."""
        self.listing_generation += 1
        threading.Thread(target=self.list_files, args=(self.listing_generation, Path(self.source().strip())),
                         daemon=True).start()
        self.root.after(50, self.poll_listing)

    def list_files(self, generation, source):
        """Rows of (relative POSIX path, size text, status); item ids are the relative paths."""
        try:
            now, rows = time.time(), []
            for path in library_files(source) if source.is_dir() else []:
                stat = path.stat()
                status = '30 分鐘內修改，暫不上傳' if now - stat.st_mtime < STALE_SECONDS else '可上傳'
                rows.append((path.relative_to(source).as_posix(), f'{stat.st_size / 1048576:,.1f} MB', status))
            self.listings.put((generation, rows, None))
        except OSError as error:
            self.listings.put((generation, [], error))

    def poll_listing(self):
        try:
            generation, rows, error = self.listings.get_nowait()
        except queue.Empty:
            self.root.after(50, self.poll_listing)
            return
        if generation != self.listing_generation:
            return  # A newer refresh is running and will report its own result.
        self.files.delete(*self.files.get_children())
        for relative, size, status in rows:
            self.files.insert('', 'end', iid=relative, text=relative, values=(size, status))
        if error:  # Keep an upload summary on screen; only a failed listing replaces it.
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
        if self.save_settings():
            self.status.set('雲端上傳設定已儲存')
            return True
        return False

    def start(self, dry_run, only=None):
        if self.worker and self.worker.is_alive():
            return
        try:
            config = validate_settings(dict(bucket=self.bucket.get(), prefix=self.prefix.get(),
                                            source=self.source(), delete=self.delete.get()))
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
        self.root.after(100, self.poll)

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
        self.root.after(100, self.poll)
