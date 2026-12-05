"""Local queue history and its read-only viewer."""
from contextlib import closing
from datetime import date, timedelta
import json
from pathlib import Path
import sqlite3
import tkinter as tk
from tkinter import font as tkfont, messagebox, ttk

from queue_worker import BT_STAGES
from queue_errors import error_details, error_info
from ui_theme import autohide, px

def elapsed_text(seconds):
    if seconds is None:
        return "—"
    hours, seconds = divmod(max(0, int(seconds)), 3600)
    minutes, seconds = divmod(seconds, 60)
    return f'{hours:02}:{minutes:02}:{seconds:02}'


def save_run(path, record):
    payload = json.dumps(record, ensure_ascii=False, allow_nan=False)
    paths = "\n".join(job['path'] for job in record['jobs'])
    with closing(sqlite3.connect(path, timeout=1)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, started_at TEXT NOT NULL, paths TEXT NOT NULL, data TEXT NOT NULL)")
        db.execute("CREATE INDEX IF NOT EXISTS runs_started_at ON runs(started_at)")
        db.execute("INSERT INTO runs VALUES (?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET started_at=excluded.started_at, paths=excluded.paths, data=excluded.data",
                   (record['id'], record['started_at'], paths, payload))


def find_runs(path, keyword='', start='', end='', *, limit=200, offset=0):
    return list(iter_runs(path, keyword, start, end, limit=limit, offset=offset))


def iter_runs(path, keyword='', start='', end='', *, limit=-1, offset=0):
    try:
        if start:
            date.fromisoformat(start)
        if end:
            date.fromisoformat(end)
    except ValueError as error:
        raise ValueError("日期請使用 YYYY-MM-DD 格式") from error
    if start and end and end < start:
        raise ValueError("結束日期不可早於開始日期")
    if not Path(path).exists():
        return
    clauses, values = [], []
    if keyword:
        clauses.append("instr(lower(paths), lower(?)) > 0")
        values.append(keyword)
    if start:
        clauses.append("substr(started_at, 1, 10) >= ?")
        values.append(start)
    if end:
        clauses.append("substr(started_at, 1, 10) <= ?")
        values.append(end)
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True, timeout=1)) as db:
        rows = db.execute("SELECT data FROM runs" + where + " ORDER BY started_at DESC, rowid DESC LIMIT ? OFFSET ?", [*values, limit, offset])
        for row in rows:
            yield json.loads(row[0])


def completed_jobs(record):
    return sum(job.get('status') in ('done', 'done_warning') for job in record['jobs'])


def history_totals(path):
    counts = dict(runs=0, jobs=0, elapsed_seconds=0)
    # ponytail: scan stored runs on refresh; persist aggregates if history scanning becomes slow.
    for record in iter_runs(path):
        counts['runs'] += 1
        counts['jobs'] += completed_jobs(record)
        counts['elapsed_seconds'] += record.get('elapsed_seconds') or 0
    return counts


class HistoryWindow(tk.Toplevel):
    def __init__(self, parent, path, actions, statuses):
        super().__init__(parent)
        self.title("歷史紀錄")
        self.geometry(f"{px(1200)}x{px(700)}")
        self.minsize(px(820), px(480))
        self.path, self.actions, self.statuses = path, actions, statuses
        self.records = {}
        self.pending_children = set()
        self.offset = 0
        self.query = None
        self.keyword, self.start, self.end = tk.StringVar(), tk.StringVar(), tk.StringVar()
        filters = ttk.Frame(self, padding=px(8))
        filters.pack(fill='x')
        search = ttk.Frame(self, padding=px(8, 8, 8, 0))
        search.pack(fill='x', before=filters)
        ttk.Label(search, text="漫畫名稱／路徑").pack(side='left')
        entry = ttk.Entry(search, textvariable=self.keyword)
        entry.pack(side='left', fill='x', expand=True, padx=px(8, 0))
        entry.bind('<Return>', lambda _event: self.refresh())
        for label, variable, width in (("開始日期", self.start, 12), ("結束日期", self.end, 12)):
            ttk.Label(filters, text=label).pack(side='left')
            entry = ttk.Entry(filters, textvariable=variable, width=width)
            entry.pack(side='left', padx=px(4, 8))
            entry.bind('<Return>', lambda _event: self.refresh())
        period = ttk.Menubutton(filters, text="期間")
        period_menu = tk.Menu(period, tearoff=False)
        for label, days in (("今天", 0), ("近 7 天", 6), ("近 30 天", 29), ("不限", None)):
            period_menu.add_command(label=label, command=lambda days=days: self.set_period(days))
        period.configure(menu=period_menu)
        period.pack(side='left', padx=px(0, 8))
        ttk.Button(filters, text="查詢／重新整理", command=self.refresh).pack(side='left')
        self.previous = ttk.Button(filters, text='上一頁', command=lambda: self.change_page(-1))
        self.previous.pack(side='left', padx=px(8, 2))
        self.next = ttk.Button(filters, text='下一頁', command=lambda: self.change_page(1))
        self.next.pack(side='left')
        self.note = tk.StringVar()
        note = ttk.Label(self, textvariable=self.note, padding=px(8, 0), wraplength=px(780))
        note.pack(fill='x')
        note.bind('<Configure>', lambda event: event.widget.configure(wraplength=max(px(100), event.width - px(16))))
        self.totals = ttk.LabelFrame(self, text='全部歷史總累計', padding=px(8))
        self.totals.pack(side='bottom', fill='x', padx=px(8), pady=px(0, 8))
        summary = ttk.Frame(self.totals)
        summary.pack(fill='x', pady=px(0, 6))
        self.total_counts = {}
        for index, (key, label) in enumerate((('runs', '佇列批數'), ('jobs', '完成數'), ('elapsed', '累計耗時'))):
            ttk.Label(summary, text=label).grid(row=0, column=index * 2, padx=px(0, 6))
            variable = tk.StringVar()
            self.total_counts[key] = variable
            ttk.Entry(summary, textvariable=variable, state='readonly', width=14).grid(row=0, column=index * 2 + 1, sticky='ew', padx=px(0, 12))
            summary.columnconfigure(index * 2 + 1, weight=1)
        note = ttk.Label(self.totals, text="耗時為各批次加總，可能重疊。", wraplength=px(780))
        note.pack(fill='x')
        panes = ttk.Panedwindow(self, orient='vertical')
        panes.pack(fill='both', expand=True, padx=px(8), pady=px(8))
        listing = ttk.LabelFrame(panes, text='執行紀錄', padding=px(4))
        detail = ttk.LabelFrame(panes, text='選取項目明細', padding=px(4))
        panes.add(listing, weight=1)
        panes.add(detail, weight=1)
        columns = ('end', 'status', 'jobs', 'elapsed', 'error_reason')
        self.tree = ttk.Treeview(listing, columns=columns, show='tree headings', selectmode='browse', height=8)
        self.tree.heading('#0', text="開始時間／資料夾")
        self.tree.column('#0', width=px(320), minwidth=px(160))
        for key, title, width in zip(columns, ("完成時間", "狀態", "完成數", "耗時", "錯誤原因"),
                                     (160, 100, 65, 90, 220)):
            self.tree.heading(key, text=title)
            self.tree.column(key, width=px(width), minwidth=px(40), stretch=False)
        scroll = ttk.Scrollbar(listing, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.bind('<Configure>', self.fit_columns)
        self.tree.grid(row=0, column=0, sticky='nsew')
        scroll.grid(row=0, column=1, sticky='ns')
        autohide(scroll)
        listing.rowconfigure(0, weight=1)
        listing.columnconfigure(0, weight=1)
        self.details = ttk.Notebook(detail)
        self.details.pack(fill='both', expand=True)
        self.detail_tables = {}
        for key, title in (('basic', '基本資料'), ('stages', '各階段耗時')):
            frame = ttk.Frame(self.details)
            self.details.add(frame, text=title)
            columns = ('field', 'value')
            table = ttk.Treeview(frame, columns=columns, show='headings', height=5)
            for column in columns:
                table.heading(column, text='欄位' if column == 'field' else '資料')
                table.column(column, width=px(130) if column == 'field' else px(550), minwidth=px(40),
                             stretch=column == 'value')
            vertical = ttk.Scrollbar(frame, command=table.yview)
            horizontal = ttk.Scrollbar(frame, orient='horizontal', command=table.xview)
            table.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
            table.grid(row=0, column=0, sticky='nsew')
            vertical.grid(row=0, column=1, sticky='ns')
            horizontal.grid(row=1, column=0, sticky='ew')
            frame.rowconfigure(0, weight=1)
            frame.columnconfigure(0, weight=1)
            autohide(vertical)
            autohide(horizontal)
            self.detail_tables[key] = table
        self.tree.bind('<<TreeviewSelect>>', lambda _event: self.show_details())
        self.tree.bind('<<TreeviewOpen>>', lambda _event: self.load_children(self.tree.focus()))
        self.refresh()

    def set_period(self, days):
        """Fill the date filters with the last days + 1 days (None clears them) and search."""
        today = date.today()
        self.start.set('' if days is None else (today - timedelta(days=days)).isoformat())
        self.end.set('' if days is None else today.isoformat())
        self.refresh()

    def fit_columns(self, event=None):
        width = max(1, self.tree.winfo_width() - 4)
        font = tkfont.Font(root=self, font=ttk.Style(self.tree).lookup("Treeview", "font") or "TkDefaultFont")
        samples = {'#0': '2026-09-14 20:04:28', 'end': '2026-09-14 21:05:08',
                   'status': "完成（有異常）", 'jobs': '999', 'elapsed': '999:59:59'}
        sizes = {key: max(font.measure(value), font.measure(self.tree.heading(key, 'text'))) + px(20)
                 for key, value in samples.items()}
        sizes['#0'] += px(20)  # Reserve the tree expander.
        columns = ['end', 'status', 'jobs', 'elapsed']
        if sum(sizes.values()) > width:
            columns.remove('end')  # Full timestamps remain in the selected record's details.
        elif width - sum(sizes.values()) >= px(240):
            # Spare width shows error reasons instead of an empty, over-wide first column.
            sizes['error_reason'] = (width - sum(sizes.values())) // 2
            columns.append('error_reason')
        visible = ['#0', *columns]
        self.tree.configure(displaycolumns=columns)
        total = sum(sizes[key] for key in visible)
        scale = min(1, width / total)
        remaining = width
        for key in columns:
            size = max(1, int(sizes[key] * scale))
            self.tree.column(key, width=size, minwidth=px(1), stretch=False,
                             anchor='e' if key == 'jobs' else 'w')
            remaining -= size
        self.tree.column('#0', width=max(1, remaining), minwidth=px(1), stretch=False)
        self.tree.xview_moveto(0)

    def refresh(self, totals=True):
        """Reload the page; paging skips the all-history totals, which do not depend on the page."""
        query = (self.keyword.get().strip(), self.start.get().strip(), self.end.get().strip())
        offset = self.offset if query == self.query else 0
        try:
            rows = find_runs(self.path, *query, limit=201, offset=offset)
            totals = history_totals(self.path) if totals else None
        except (OSError, sqlite3.Error, ValueError) as error:
            messagebox.showerror("歷史紀錄讀取失敗", str(error), parent=self)
            return False
        self.query = query
        self.offset = offset
        self.previous.configure(state='normal' if self.offset else 'disabled')
        self.next.configure(state='normal' if len(rows) > 200 else 'disabled')
        rows = rows[:200]
        if totals is not None:
            self.show_totals(totals)
        selected = self.tree.selection()
        expanded = {item for item in self.records if self.tree.exists(item) and self.tree.item(item, 'open')}
        self.tree.delete(*self.tree.get_children())
        self.records = {}
        self.pending_children.clear()
        for record in rows:
            self.tree.insert('', 'end', iid=record['id'], open=False,
                             text=record['started_at'][:19].replace('T', ' '), values=(
                (record.get('finished_at') or '—')[:19].replace('T', ' '),
                "未結束" if record['status'] == 'running' else self.statuses[record['status']],
                completed_jobs(record), elapsed_text(record.get('elapsed_seconds')), ''))
            self.records[record['id']] = record, None
            if record['jobs']:
                self.pending_children.add(record['id'])
                self.tree.insert(record['id'], 'end')
            if record['id'] in expanded:
                self.load_children(record['id'])
                self.tree.item(record['id'], open=True)
        self.note.set("第 {0} 頁｜顯示 {1} 筆（每頁 200 筆）；日期 YYYY-MM-DD，留白不限。展開批次查看章節，選取後查看明細。".format(self.offset // 200 + 1, len(rows)))
        restored = [item for item in selected if self.tree.exists(item)]
        if restored:
            self.tree.selection_set(restored)
        elif rows:
            self.tree.selection_set(rows[0]['id'])
        self.show_details()
        self.fit_columns()
        return True

    def show_totals(self, totals):
        for key in ('runs', 'jobs'):
            self.total_counts[key].set(f"{totals[key]:,}")
        self.total_counts['elapsed'].set(elapsed_text(totals['elapsed_seconds']))

    def change_page(self, direction):
        previous = self.offset
        self.offset = max(0, self.offset + direction * 200)
        if not self.refresh(totals=False):
            self.offset = previous

    def load_children(self, item):
        if item not in self.pending_children:
            return
        self.pending_children.remove(item)
        self.tree.delete(*self.tree.get_children(item))
        record, _ = self.records[item]
        for index, job in enumerate(record['jobs'], 1):
            child = self.tree.insert(item, 'end', iid=f'job:{record["id"]}:{index}', text=f"{index}. {job['path']}", values=(
                (job.get('finished_at') or '—')[:19].replace('T', ' '),
                self.statuses[job['status']], '', elapsed_text(job.get('elapsed_seconds')),
                error_info(job['status'], job.get('error', ''))[1]))
            self.records[child] = record, job

    def show_details(self):
        for table in self.detail_tables.values():
            table.delete(*table.get_children())
        selected = self.tree.selection()
        if not selected or selected[0] not in self.records:
            return
        record, job = self.records[selected[0]]
        source = job if job is not None else record
        fields = [("項目", "本次佇列累計" if job is None else job['path']),
                  ("狀態", self.statuses[source['status']]),
                  ("開始時間", source.get('started_at') or '—'),
                  ("完成時間", source.get('finished_at') or '—'),
                  ("最後儲存時間", record.get('saved_at') or '—'),
                  ("累計耗時", elapsed_text(source.get('elapsed_seconds')))]
        jobs = record['jobs'] if job is None else [job]
        if job is None:
            fields.append(("完成數", completed_jobs(record)))
        else:
            fields.append(("動作", self.actions[job['action']]))
            diagnostic = error_details(job['status'], job.get('error', ''))
            if diagnostic:
                fields.append(("錯誤原因", diagnostic))
        for label, value in fields:
            self.detail_tables['basic'].insert('', 'end', values=(label, value))
        for stage in BT_STAGES:
            values = [item['stage_seconds'][stage] for item in jobs if stage in item.get('stage_seconds', {})]
            self.detail_tables['stages'].insert('', 'end', values=(stage, elapsed_text(sum(values) if values else None)))
