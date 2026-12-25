"""Local queue history and its read-only viewer."""
from contextlib import closing
from datetime import date, timedelta
import json
from pathlib import Path
import sqlite3
import tkinter as tk
from tkinter import font as tkfont, messagebox, ttk

from queue_worker import BT_STAGES
from queue_errors import error_details, error_info, error_text
from ui_interactions import show_text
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
    """All-history totals summed inside SQLite, so no stored run is decoded in Python."""
    if not Path(path).exists():
        return dict(runs=0, jobs=0, elapsed_seconds=0)
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True, timeout=1)) as db:
        runs, jobs, elapsed = db.execute(
            "SELECT count(*), coalesce(sum((SELECT count(*) FROM json_each(data, '$.jobs')"
            " WHERE json_extract(value, '$.status') IN ('done', 'done_warning'))), 0),"
            " total(json_extract(data, '$.elapsed_seconds')) FROM runs").fetchone()
    return dict(runs=runs, jobs=jobs, elapsed_seconds=elapsed)


class HistoryWindow(tk.Toplevel):
    def __init__(self, parent, path, actions, statuses):
        super().__init__(parent)
        self.title("歷史紀錄")
        self.geometry(f"{px(1000)}x{px(640)}")
        self.minsize(px(820), px(480))
        self.path, self.actions, self.statuses = path, actions, statuses
        self.records = {}
        self.pending_children = set()
        self.offset = 0
        self.query = None
        # Dates come from the Period menu only; empty means no limit.
        self.keyword, self.start, self.end = tk.StringVar(), tk.StringVar(), tk.StringVar()
        bar = ttk.Frame(self, padding=px(8, 8, 8, 4))
        bar.pack(fill='x')
        ttk.Label(bar, text="搜尋").pack(side='left')
        entry = ttk.Entry(bar, textvariable=self.keyword)
        entry.pack(side='left', fill='x', expand=True, padx=px(6, 8))
        entry.bind('<Return>', lambda _event: self.refresh())
        self.period = ttk.Menubutton(bar, text="期間：不限")
        period_menu = tk.Menu(self.period, tearoff=False)
        for label, days in (("今天", 0), ("近 7 天", 6), ("近 30 天", 29), ("不限", None)):
            period_menu.add_command(label=label, command=lambda label=label, days=days: (
                self.period.configure(text=f"期間：{label}"), self.set_period(days)))
        self.period.configure(menu=period_menu)
        self.period.pack(side='left')
        self.next = ttk.Button(bar, text='下一頁', width=0, command=lambda: self.change_page(1))
        self.next.pack(side='right', padx=px(4, 0))
        self.previous = ttk.Button(bar, text='上一頁', width=0, command=lambda: self.change_page(-1))
        self.previous.pack(side='right', padx=px(8, 0))
        self.note = tk.StringVar()
        self.total_counts = {key: tk.StringVar() for key in ('runs', 'jobs', 'elapsed')}
        self.totals = ttk.Label(self, textvariable=self.note, style="Muted.TLabel", padding=px(8, 0, 8, 8))
        self.totals.pack(side='bottom', fill='x')
        columns = ('end', 'status', 'jobs', 'elapsed', 'error_reason')
        listing = ttk.Frame(self, padding=px(8, 0))
        listing.pack(fill='both', expand=True)
        self.tree = ttk.Treeview(listing, columns=columns, show='tree headings', selectmode='browse', height=8)
        self.tree.heading('#0', text="開始時間／章節")
        self.tree.column('#0', width=px(320), minwidth=px(160))
        for key, title, width in zip(columns, ("完成時間", "狀態", "完成數", "耗時", "錯誤原因"),
                                     (160, 100, 65, 90, 220)):
            self.tree.heading(key, text=title)
            self.tree.column(key, width=px(width), minwidth=px(40), stretch=False)
        scroll = ttk.Scrollbar(listing, command=self.tree.yview)
        self.tree.configure(yscrollcommand=autohide(scroll))
        self.tree.bind('<Configure>', self.fit_columns)
        self.tree.grid(row=0, column=0, sticky='nsew')
        scroll.grid(row=0, column=1, sticky='ns')
        listing.rowconfigure(0, weight=1)
        listing.columnconfigure(0, weight=1)
        # One small table for the selected batch or chapter: fields first, then stage times.
        self.details = ttk.Frame(self, padding=px(8, 6, 8, 6))
        self.details.pack(fill='x', after=self.totals, side='bottom')
        table = ttk.Treeview(self.details, columns=('field', 'value'), show='', height=6)
        table.column('field', width=px(130), minwidth=px(40), stretch=False)
        table.column('value', width=px(550), minwidth=px(40), stretch=True)
        vertical = ttk.Scrollbar(self.details, command=table.yview)
        horizontal = ttk.Scrollbar(self.details, orient='horizontal', command=table.xview)
        table.configure(yscrollcommand=autohide(vertical), xscrollcommand=autohide(horizontal))
        table.grid(row=0, column=0, sticky='nsew')
        vertical.grid(row=0, column=1, sticky='ns')
        horizontal.grid(row=1, column=0, sticky='ew')
        self.details.columnconfigure(0, weight=1)
        self.detail_tables = {'basic': table}
        self.tree.bind('<<TreeviewSelect>>', lambda _event: self.show_details())
        self.tree.bind('<Double-1>', self.show_error)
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
        self.page_text = "第 {0} 頁 · {1} 批".format(self.offset // 200 + 1, len(rows))
        self.show_note()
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

    def show_note(self):
        """Bottom line: this page, then all-history totals (batch times may overlap)."""
        counts = {key: variable.get() for key, variable in self.total_counts.items()}
        self.note.set("{0}｜全部 {runs} 批 · 完成 {jobs} 項 · 累計 {elapsed}（各批加總，可能重疊）".format(
            getattr(self, 'page_text', ''), **counts))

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

    def show_error(self, event):
        """Double-click on a chapter: its original error in a window."""
        record, job = self.records.get(self.tree.identify_row(event.y), (None, None))
        if job is None or self.tree.identify_region(event.x, event.y) not in ('tree', 'cell'):
            return
        show_text(self, "工作詳情", error_text(
            f"{job['path']}\n{self.actions[job['action']]} / {self.statuses[job['status']]}", job['status'], job.get('error', '')))
        return 'break'

    def show_details(self):
        table = self.detail_tables['basic']
        table.delete(*table.get_children())
        selected = self.tree.selection()
        if not selected or selected[0] not in self.records:
            return
        record, job = self.records[selected[0]]
        source = job if job is not None else record
        fields = [("項目", "本次佇列累計" if job is None else job['path']),
                  ("狀態", self.statuses[source['status']]),
                  ("開始時間", (source.get('started_at') or '—')[:19].replace('T', ' ')),
                  ("完成時間", (source.get('finished_at') or '—')[:19].replace('T', ' ')),
                  ("累計耗時", elapsed_text(source.get('elapsed_seconds')))]
        jobs = record['jobs'] if job is None else [job]
        if job is None:
            fields.append(("完成數", completed_jobs(record)))
        else:
            fields.append(("動作", self.actions[job['action']]))
            diagnostic = error_details(job['status'], job.get('error', ''))
            if diagnostic:
                fields.append(("錯誤原因", diagnostic))
        for stage in BT_STAGES:
            values = [item['stage_seconds'][stage] for item in jobs if stage in item.get('stage_seconds', {})]
            if values:
                fields.append((stage, elapsed_text(sum(values))))
        for label, value in fields:
            table.insert('', 'end', values=(label, value))
