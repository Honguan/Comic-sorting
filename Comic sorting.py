import ctypes
import os
import queue
import sys
import threading
import time
from datetime import datetime
from decimal import Decimal
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk, font as tkfont
from translation_queue import ENQUEUE_HINT, TranslationQueue
from gcs_upload import GcsUploadPanel
from pane_zoom import PaneZoom
from app_logging import configure_logging, logger, log_path, redact
import ui_theme
from ui_theme import SEARCH_DELAY, TreeTooltip, apply_theme, autohide, px, restart_after
from ui_interactions import (LibraryTree, bind_search_shortcuts, bind_table_shortcuts, copy_manga_names, details_text,
                             scroll_frame)
from comic_core import (
    FOLDER_KINDS, chapter_number, folder_kind, image_files, translation_status,
    natural_sort_key, updated_at, folder_size, format_size,
    clear_work_folders, delete_manga_folder, remove_completed_series,
    output_path_for, validate_cbz, create_cbz, load_json, save_json, export_chapter,
    rescan_series, scan_folder_data,
)


SETTINGS_FILENAME = "comic-sorting.settings.json"
SERIES_SORT_FIELDS = {"updated": "更新時間", "name": "系列名稱", "size": "資料夾大小", "chapters": "章節數"}
LIBRARY_COLUMNS = {"kind": "資料夾類型", "status": "狀態", "size": "資料夾大小", "updated": "更新時間", "pages": "頁數"}


def resource_path(relative_path):
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).parent))
    return base / relative_path


def settings_path():
    base = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).parent
    return base / SETTINGS_FILENAME


class FileAggregatorApp:
    def __init__(self, root):
        self.root = root
        self.history_path = settings_path().with_name("comic-sorting.history.sqlite3")
        self.root.report_callback_exception = self.report_callback_exception
        settings = load_json(settings_path(), {}, strict=True)
        apply_theme(root)
        icon = resource_path("assets/comic-sorting.ico")
        if icon.is_file():
            self.root.iconbitmap(default=icon)
        self.root.title("漫畫工作台")
        self.root.minsize(px(820), px(640))
        size = settings.get("window_size")
        self.window_size = None
        self.window_maximized = settings.get("window_maximized") is True
        if isinstance(size, list) and len(size) == 2 and all(type(value) is int and value > 0 for value in size):
            width = max(px(820), min(px(size[0]), self.root.winfo_screenwidth()))
            height = max(px(640), min(px(size[1]), self.root.winfo_screenheight()))
            self.window_size = [round(width / ui_theme.SCALE), round(height / ui_theme.SCALE)]
            self.root.geometry(f"{width}x{height}")
        self.folders = []
        self.series_groups = {}
        self.tree_items = {}
        self.chapter_updates = {}
        self.chapter_sizes = {}
        self.chapter_page_counts = {}
        self.ready_chapters = set()
        self.events = queue.Queue()
        self.scan_events = queue.Queue()
        self.scan_count = 0
        self.scan_started = time.monotonic()
        self.manga_busy = False
        self.base_path = tk.StringVar(value=settings.get("manga_path", ""))
        self.komga_path = tk.StringVar(value=settings.get("komga_path", ""))
        self.export_webp = tk.BooleanVar(value=settings.get("export_webp") is True)
        self.search_text = tk.StringVar()
        self.scan_data = None
        self.search_after = None
        self.applied_query = ""
        self.expanded_series = set()
        self.series_sort = settings.get("series_sort", "updated")
        if self.series_sort not in tuple(SERIES_SORT_FIELDS):
            self.series_sort = "updated"
        self.series_sort_descending = settings.get("series_sort_descending", True) is True
        shown = settings.get("library_columns", ["pages"])
        shown = shown if isinstance(shown, list) else ["pages"]
        self.library_columns = {column: tk.BooleanVar(value=column in shown) for column in LIBRARY_COLUMNS}

        self.build_library_panel()
        self.build_work_tabs()
        self.gcs_tab = ttk.Frame(self.work_tabs)
        self.gcs_upload = GcsUploadPanel(self.root, self.gcs_tab, settings, self.gcs_tab,
                                         self.komga_path.get, self.save_settings)

        self.translation_queue = TranslationQueue(self, settings)
        self.work_tabs.add(self.gcs_tab, text="雲端上傳")
        self.work_tabs.bind("<<NotebookTabChanged>>", lambda _event: self.work_tabs.select() == str(self.gcs_tab)
                            and self.gcs_upload.refresh(), add="+")
        self.window_grip = ttk.Sizegrip(root)
        self.window_grip.place(relx=1, rely=1, anchor="se")
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.root.bind("<Configure>", self.remember_window_size, add="+")
        if self.window_maximized and os.name == "nt":
            self.root.state("zoomed")
        self.update_library_empty()
        if self.base_path.get() and Path(self.base_path.get()).is_dir():
            self.load_folders()

    def build_library_panel(self):
        self.pending_chapters = {}
        self.current_series = tk.StringVar(value="請先選擇漫畫")
        self.series_choices = {}
        self.panes = ttk.Panedwindow(self.root, orient="horizontal")
        self.panes.pack(fill="both", expand=True, padx=px(10), pady=px(8))
        self.panes.bind("<Map>", self.initialize_panes)
        self.pane_zoom = PaneZoom(self.panes, self.root, self.finish_pane_layout)
        manga = ttk.Frame(self.panes, padding=px(8), width=px(360))
        # A pane's size request resets its sash, so content re-layout must not reopen a collapsed library.
        manga.pack_propagate(False)
        header = ttk.Frame(manga)
        header.pack(fill="x", pady=px(0, 6))
        ttk.Label(header, text="漫畫庫", style="TLabelframe.Label").pack(side="left")
        self.panes.add(manga, weight=0)
        path_row = ttk.Frame(manga)
        path_row.pack(fill="x")
        self.path_entry = ttk.Entry(path_row, textvariable=self.base_path)
        self.path_entry.pack(fill="x")
        path_buttons = ttk.Frame(manga)
        path_buttons.pack(fill="x", pady=px(4, 0))
        self.browse_button = ttk.Button(path_buttons, text="瀏覽", command=self.browse)
        self.browse_button.pack(side="left", fill="x", expand=True)
        self.rescan_button = ttk.Button(path_buttons, text="重新掃描", command=self.load_folders)
        self.rescan_button.pack(side="left", fill="x", expand=True, padx=px(4, 0))
        self.path_entry.bind("<Return>", lambda _event: self.load_folders())

        search_row = ttk.Frame(manga)
        search_row.pack(fill="x", pady=px(8, 0))
        ttk.Label(search_row, text="搜尋").pack(side="left", padx=px(0, 4))
        self.search_entry = ttk.Entry(search_row, textvariable=self.search_text)
        self.search_entry.pack(side="left", fill="x", expand=True)
        self.search_entry.configure(width=8)
        self.library_menu = library_menu = ttk.Menubutton(header, text="工具")
        self.tools_menu = menu = tk.Menu(library_menu, tearoff=False)
        menu.add_command(label="匯出漫畫名稱", command=self.export_manga_names)
        menu.add_command(label="立即清理已匯出快取", command=self.confirm_cleanup)
        sort_menu = tk.Menu(menu, tearoff=False)
        for field, title in SERIES_SORT_FIELDS.items():
            sort_menu.add_command(label=title, command=lambda key=field: self.sort_by_column(key))
        menu.add_cascade(label="排序", menu=sort_menu)
        column_menu = tk.Menu(menu, tearoff=False)
        for column, title in LIBRARY_COLUMNS.items():
            column_menu.add_checkbutton(label=title, variable=self.library_columns[column],
                                        command=self.library_columns_changed)
        menu.add_cascade(label="顯示欄位", menu=column_menu)
        library_menu.configure(menu=menu)
        library_menu.pack(side="right")
        self.selection_text = tk.StringVar(value="已選取 {0} 個資料夾".format(0))
        self.search_text.trace_add("write", self.filter_folders)

        manga_footer = ttk.Frame(manga)
        manga_footer.pack(side="bottom", fill="x")
        list_frame = ttk.Frame(manga)
        list_frame.pack(fill="both", expand=True, pady=px(8))
        self.folder_tree = LibraryTree(
            list_frame, self.load_series_children,
            columns=tuple(LIBRARY_COLUMNS), displaycolumns=self.shown_library_columns(),
            show="tree headings", selectmode="extended", height=6)
        self.update_sort_headings()
        self.folder_tree.column("#0", width=px(230), minwidth=px(160))
        for column, title, width in (("kind", "資料夾類型", 110), ("status", "狀態", 190),
                                     ("size", "資料夾大小", 110), ("updated", "更新時間", 180), ("pages", "頁數", 80)):
            self.folder_tree.heading(column, text=title)
            self.folder_tree.column(column, width=px(width), stretch=False)
        vertical = ttk.Scrollbar(list_frame, command=self.folder_tree.yview)
        horizontal = ttk.Scrollbar(list_frame, orient="horizontal", command=self.folder_tree.xview)
        self.folder_tree.configure(yscrollcommand=autohide(vertical), xscrollcommand=autohide(horizontal))
        self.library_empty = ttk.Label(list_frame, style="Muted.TLabel", justify="center",
                                       background=ttk.Style(self.root).lookup("Treeview", "fieldbackground"))
        self.folder_tooltip = TreeTooltip(self.folder_tree)
        self.folder_tree.grid(row=0, column=0, sticky="nsew")
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal.grid(row=1, column=0, sticky="ew")
        list_frame.rowconfigure(0, weight=1)
        list_frame.columnconfigure(0, weight=1)
        self.folder_details = tk.StringVar()
        _details, self.folder_details_label = details_text(list_frame, self.folder_details,
                                                           row=2, column=0, columnspan=2, sticky="ew", pady=px(6, 0))
        self.folder_tree.tag_configure("translated", foreground="#166534")  # translated: adding it only exports
        self.folder_tree.bind("<Configure>", self.fit_folder_columns)
        self.folder_tree.bind("<<TreeviewSelect>>", self.on_tree_select)
        self.folder_tree.bind("<Double-1>", self.add_chapter_to_queue)
        self.chapter_drag = None
        self.folder_tree.bind("<ButtonPress-1>", self.begin_chapter_drag)
        self.folder_tree.bind("<B1-Motion>", self.drag_chapters)
        self.folder_tree.bind("<ButtonRelease-1>", self.drop_chapters)
        copy_paths = bind_table_shortcuts(self.folder_tree, self.selected_chapters)
        self.root.bind("<Control-f>", bind_search_shortcuts(
            self.search_entry, self.search_text, self.apply_filter, self.folder_tree))
        self.folder_context_menu = tk.Menu(self.folder_tree, tearoff=False)
        self.folder_context_menu.add_command(label="刪除章節資料夾…")
        for label in ("全選所有資料夾", "全選單一章節", "全選整合資料夾"):
            self.folder_context_menu.add_command(label=label)
        self.folder_context_menu.add_separator()
        self.folder_context_menu.add_command(label="複製完整路徑", accelerator="Ctrl+C", command=copy_paths)
        self.folder_context_menu.add_command(label="複製漫畫名稱", command=lambda: copy_manga_names(
            self.folder_tree, (path if kind == "series" else path.parent
                               for kind, path in (self.tree_items[item] for item in self.folder_tree.selection()))))
        self.folder_tree.bind("<Button-3>", self.show_folder_context_menu)

        scan_row = ttk.Frame(manga_footer)
        scan_row.pack(fill="x")
        self.scan_progress = ttk.Progressbar(scan_row, mode="indeterminate")
        self.scan_status_text = tk.StringVar(value="尚未掃描")
        self.scan_status_label = ttk.Label(scan_row, textvariable=self.scan_status_text, wraplength=px(300), style="Muted.TLabel")
        self.scan_status_label.pack(side="left", fill="x", expand=True)
        # Adding acts on this list's selection, so the button sits under it.
        enqueue_row = ttk.Frame(manga_footer)
        enqueue_row.pack(fill="x", pady=px(4, 0))
        self.enqueue_button = ttk.Button(enqueue_row, text="加入佇列", style="Accent.TButton",
                                         command=lambda: self.translation_queue.add_selected())
        self.enqueue_button.pack(side="right")
        ttk.Label(enqueue_row, textvariable=self.selection_text, style="Muted.TLabel", width=1).pack(
            side="left", fill="x", expand=True, padx=px(0, 8))
        self.scan_status_label.bind("<Configure>", lambda event: self.scan_status_label.configure(wraplength=event.width)
                                    if event.width > 100 and not self.pane_zoom.animating else None)


    def build_enqueue_panel(self, parent):
        # Shown only while the queue is empty; TranslationQueue.update_controls packs and removes it.
        self.enqueue_hint = hint = ttk.Label(parent, text=ENQUEUE_HINT, style="Muted.TLabel", width=1, wraplength=px(300))
        hint.pack(fill="x", pady=px(0, 8))
        hint.bind("<Configure>", lambda event: hint.configure(wraplength=event.width) if event.width > 100 else None)

    def update_library_empty(self):
        """A centered hint over the empty library list saying what to do next."""
        text = "" if self.folder_tree.get_children() else (
            "按「瀏覽」選擇漫畫資料夾" if not self.scan_data else
            "沒有符合搜尋的漫畫" if self.applied_query else "這個資料夾裡沒有漫畫")
        if text:
            self.library_empty.configure(text=text)
            self.library_empty.place(in_=self.folder_tree, relx=.5, rely=.4, anchor="center")
        else:
            self.library_empty.place_forget()


    def series_name(self, series):
        base = self.scan_data[0] if self.scan_data else None
        return str(series.relative_to(base)) if base and series != base else series.name

    def open_gcs(self):
        self.work_tabs.select(self.gcs_tab)
        self.gcs_upload.refresh()


    def initialize_panes(self, _event):
        self.panes.unbind("<Map>")
        self.panes.sashpos(0, min(px(360), max(px(260), int(self.panes.winfo_width() * .30))))

    def build_work_tabs(self):
        self.work_tabs = ttk.Notebook(self.panes)
        self.panes.add(self.work_tabs, weight=1)
        self.queue_tab = ttk.Frame(self.work_tabs)
        self.settings_tab = ttk.Frame(self.work_tabs)
        self.work_tabs.add(self.queue_tab, text="主佇列")
        self.work_tabs.add(self.settings_tab, text="設定")
        # Settings and notifications share one page, so it scrolls on short windows.
        self.settings_canvas, self.settings_body = scroll_frame(self.settings_tab)

        export = ttk.LabelFrame(self.settings_body, text="Komga 匯出", padding=px(8))
        export.pack(fill="x", padx=px(8), pady=px(8))
        komga_row = ttk.Frame(export)
        komga_row.pack(fill="x")
        ttk.Label(komga_row, text="Komga 輸出路徑：").pack(side="left")
        self.komga_entry = ttk.Entry(komga_row, textvariable=self.komga_path)
        self.komga_entry.pack(side="left", fill="x", expand=True)
        self.browse_komga_button = ttk.Button(
            komga_row, text="瀏覽", command=self.browse_komga)
        self.browse_komga_button.pack(side="left", padx=px(6, 0))

    def remember_window_size(self, event):
        if event.widget != self.root:
            return
        state = self.root.state()
        if state in ("normal", "zoomed"):
            self.window_maximized = state == "zoomed"
            if state == "normal" and event.width >= px(820) and event.height >= px(640):
                # Saved in 96-DPI pixels so the size survives a display scaling change.
                self.window_size = [round(event.width / ui_theme.SCALE), round(event.height / ui_theme.SCALE)]

    def save_settings(self):
        try:
            save_json(settings_path(), {
                "manga_path": self.base_path.get(),
                "komga_path": self.komga_path.get(),
                "export_webp": self.export_webp.get(),
                "series_sort": self.series_sort,
                "series_sort_descending": self.series_sort_descending,
                "library_columns": list(self.shown_library_columns()),
                "window_size": self.window_size,
                "window_maximized": self.window_maximized,
                **(self.translation_queue.settings() if hasattr(self, "translation_queue") else {}),
                **(self.gcs_upload.settings() if hasattr(self, "gcs_upload") else {}),
            })
            return True
        except OSError as error:
            logger.exception("settings_save_failed path=%s", settings_path())
            messagebox.showerror(
                "設定保存失敗",
                "無法寫入 EXE 同目錄的設定檔：\n{0}\n\n{1}".format(settings_path(), error))
            return False

    def report_callback_exception(self, exception_type, error, traceback):
        logger.error("ui_callback_failed", exc_info=(exception_type, error, traceback))
        messagebox.showerror("Comic sorting 錯誤", redact(str(error)) + "；紀錄：{0}".format(log_path()))

    def export_manga_names(self):
        if not self.scan_data or not self.series_groups:
            messagebox.showinfo("匯出漫畫名稱", "目前沒有可匯出的漫畫，請先掃描漫畫路徑。", parent=self.root)
            return
        base = self.scan_data[0]
        names = [series.name if series == base else str(series.relative_to(base))
                 for series in self.sorted_series(base)]
        target = filedialog.asksaveasfilename(
            parent=self.root, title="匯出漫畫名稱", defaultextension=".txt",
            initialfile="manga-names.txt", filetypes=[("TXT", "*.txt")])
        if not target:
            return
        try:
            Path(target).write_text("\n".join(names) + "\n", encoding="utf-8-sig")
        except OSError as error:
            messagebox.showerror("匯出漫畫名稱", "匯出失敗：{0}".format(error), parent=self.root)
            return
        messagebox.showinfo("匯出漫畫名稱", "已匯出 {0} 個漫畫名稱：\n{1}".format(len(names), target), parent=self.root)

    def update_sort_headings(self):
        for column, field, title in (("#0", "name", "漫畫 / 章節"),
                                     ("status", "chapters", "狀態"),
                                     ("size", "size", "資料夾大小"),
                                     ("updated", "updated", "更新時間")):
            if field == self.series_sort:
                title += " ↓" if self.series_sort_descending else " ↑"
            self.folder_tree.heading(column, text=title, command=lambda key=field: self.sort_by_column(key))

    def sort_by_column(self, field):
        previous = self.series_sort, self.series_sort_descending
        self.series_sort_descending = not self.series_sort_descending if field == self.series_sort else False
        self.series_sort = field
        if not self.save_settings():
            self.series_sort, self.series_sort_descending = previous
            return
        self.update_sort_headings()
        if self.scan_data:
            items = {self.tree_items[item][1]: item for item in self.folder_tree.get_children()}
            for index, series in enumerate(self.sorted_series(self.scan_data[0]), 1):
                if series in items:
                    item = items[series]
                    name = self.folder_tree.item(item, "text").partition(". ")[2]
                    self.folder_tree.item(item, text=f"{index}. {name}")
                    self.folder_tree.move(item, "", "end")

    def close(self):
        if self.manga_busy:
            messagebox.showwarning("工作執行中", "請等待目前工作完成，或先停止翻譯佇列。")
            return
        if self.save_settings():
            logger.info("application_close")
            self.pane_zoom.cancel()
            self.root.destroy()

    def browse(self):
        selected = filedialog.askdirectory(initialdir=self.base_path.get() or None)
        if selected:
            self.base_path.set(selected)
            self.save_settings()
            self.load_folders()

    def browse_komga(self):
        selected = filedialog.askdirectory(initialdir=self.komga_path.get() or None)
        if selected:
            self.komga_path.set(selected)
            self.save_settings()

    def load_folders(self):
        value = self.base_path.get().strip()
        base = Path(value).resolve()
        if not value or not base.is_dir():
            messagebox.showwarning("警告", "請選擇有效的漫畫路徑")
            return
        if self.manga_busy:
            return
        self.base_path.set(str(base))
        if not self.save_settings():
            return
        self.start_library_task("正在掃描…", self.scan_worker, (base,), self.poll_scan_events)

    def start_library_task(self, text, worker, args, poll):
        """Lock the library, show progress and run worker(*args) in a thread that poll() drains."""
        self.set_manga_busy(True)
        self.show_scan_progress("indeterminate")
        self.scan_progress.start(12)
        self.scan_started = time.monotonic()
        self.scan_count = 0
        self.scan_status_text.set(text)
        threading.Thread(target=worker, args=args, daemon=True).start()
        self.root.after(50, poll)

    def refresh_series(self, series_paths):
        """Rescan only the given series after a queue run; fall back to a full scan when needed."""
        base = self.scan_data[0] if self.scan_data else None
        value = self.base_path.get().strip()
        if not base or not value or Path(value).resolve() != base or self.manga_busy:
            return self.load_folders()
        self.start_library_task("正在更新…", self.scan_worker, (base, set(series_paths)), self.poll_scan_events)

    def source_is_current(self):
        if self.scan_data and self.base_path.get().strip() and Path(self.base_path.get()).resolve() != self.scan_data[0]:
            messagebox.showwarning("警告", "路徑已變更，請先成功重新掃描後再操作。", parent=self.root)
            return False
        return True

    def set_manga_busy(self, busy):
        self.manga_busy = busy
        state = "disabled" if busy else "normal"
        for widget in (self.path_entry, self.browse_button, self.rescan_button,
                       self.komga_entry, self.browse_komga_button):
            widget.configure(state=state)
        if hasattr(self, "translation_queue"):
            self.translation_queue.update_controls()

    def sync_library_controls(self, busy):
        """The queue reports busy state; the main window owns its own library controls."""
        self.enqueue_button.configure(state="normal" if not busy and self.folder_tree.selection() else "disabled")
        # Library cleanup also reads the Komga state file the queue is updating.
        self.tools_menu.entryconfigure(self.tools_menu.index("立即清理已匯出快取"), state="disabled" if busy else "normal")

    def finish_pane_layout(self):
        for widget in (self.folder_tree, self.scan_status_label, *self.translation_queue.resize_widgets):
            widget.event_generate("<Configure>", width=widget.winfo_width())
        self.translation_queue.sync_zoom_button()  # Dragging the sash cancels a zoom.

    def show_tab(self, tab):
        self.work_tabs.select(tab)

    def show_scan_progress(self, mode):
        self.scan_progress.configure(mode=mode, value=0)
        self.scan_progress.pack(
            side="left", fill="x", expand=True, before=self.scan_status_label)

    def hide_scan_progress(self):
        self.scan_progress.stop()
        self.scan_progress.pack_forget()

    def scan_worker(self, base, series=None):
        try:
            logger.info("scan_start path=%s series=%s", base, len(series) if series else "all")
            data = (rescan_series(base, self.scan_data[1], series) if series else
                    self.scan_folder_data(base, progress=lambda count: self.scan_events.put(("progress", count))))
            self.scan_events.put(("done", base, data))
            logger.info("scan_done path=%s", base)
        except Exception as error:
            logger.exception("scan_failed path=%s", base)
            self.scan_events.put(("error", error))

    def poll_scan_events(self):
        count = self.scan_count
        while True:
            try:
                event = self.scan_events.get_nowait()
            except queue.Empty:
                elapsed = time.monotonic() - self.scan_started
                self.scan_status_text.set("正在掃描…" + (f" {count:,}" if count else "") + f"｜{elapsed:.1f} s")
                self.root.after(50, self.poll_scan_events)
                return
            if event[0] != "progress":
                break
            count = self.scan_count = event[1]
        self.hide_scan_progress()
        self.set_manga_busy(False)
        if event[0] == "error":
            if self.scan_data:
                self.base_path.set(str(self.scan_data[0]))
            self.scan_status_text.set("掃描失敗")
            messagebox.showerror("掃描失敗", str(event[1]))
            return
        _, base, data = event
        self.base_path.set(str(base))
        self.apply_scan_data(base, data)
        self.translation_queue.render(refresh_counts=True)
        self.scan_status_text.set(self.scan_status_text.get() + f"｜{time.monotonic() - self.scan_started:.1f} s")

    scan_folder_data = staticmethod(scan_folder_data)

    def sorted_series(self, base):
        def sort_key(series):
            chapters = self.series_groups[series]
            if self.series_sort == "name":
                return natural_sort_key(str(series.relative_to(base)))
            if self.series_sort == "size":
                return sum(self.chapter_sizes[Path(item[0])] for item in chapters)
            if self.series_sort == "chapters":
                return len(chapters)
            return max(self.chapter_updates[Path(item[0])] for item in chapters)

        return sorted(self.series_groups, key=sort_key, reverse=self.series_sort_descending)

    def apply_scan_data(self, base, data):
        view = self.folder_tree.yview() if self.scan_data and self.scan_data[0] == base else ()
        self.scan_data = (base, data)
        selected_paths = {self.tree_items[item][1] for item in self.folder_tree.selection()}
        # A search opens every match, so only remember expansion from an unfiltered tree.
        if not self.applied_query:
            self.expanded_series = {self.tree_items[item][1] for item in self.folder_tree.get_children()
                                    if self.folder_tree.item(item, "open")}
        query = self.search_text.get().strip().casefold()
        self.applied_query = query
        (self.folders, self.series_groups, self.chapter_updates,
         self.chapter_sizes, self.ready_chapters, details, self.chapter_page_counts) = data
        existing_items = self.folder_tree.get_children()
        self.series_choices = {self.series_name(series): series for series in self.sorted_series(base)}
        if existing_items:
            self.folder_tree.delete(*existing_items)
        self.tree_items = {}
        self.pending_chapters = {}
        selected_parents = []
        for series_index, series in enumerate(self.series_choices.values(), 1):
            visible = {item[0] for item in self.series_groups[series]
                       if not query or query in str(series).casefold() or query in item[1].casefold()}
            if not visible:
                continue
            chapters = [Path(item[0]) for item in self.series_groups[series]]
            modified = max(self.chapter_updates[chapter] for chapter in chapters)
            series_name = self.series_name(series)
            parent = self.folder_tree.insert(
                "", "end", text=f"{series_index}. {series_name}", open=bool(query) or series in self.expanded_series,
                values=("", "{0} 單一｜{1} 整合".format(
                            sum(folder_kind(name) == "chapter" for _, name, _ in self.series_groups[series]),
                            sum(folder_kind(name) == "merged" for _, name, _ in self.series_groups[series])),
                        format_size(sum(self.chapter_sizes[chapter] for chapter in chapters)),
                        datetime.fromtimestamp(modified).strftime("%Y-%m-%d %H:%M:%S"),
                        f"{sum(self.chapter_page_counts[chapter] for chapter in chapters):,}"))
            self.tree_items[parent] = ("series", series)
            if series in selected_paths:
                selected_parents.append(parent)
            self.pending_chapters[parent] = (visible, selected_paths)
            self.folder_tree.insert(parent, 'end')
            if self.folder_tree.item(parent, 'open') or any(chapter in selected_paths for chapter in chapters
                                                            if str(chapter) in visible):
                self.load_series_children(parent)
        if selected_parents:
            self.folder_tree.selection_add(selected_parents)
        self.scan_status_text.set("{0} 部漫畫 · {1} 個資料夾".format(
            len(self.series_groups), len(self.folders)))

        if view:
            self.folder_tree.yview_moveto(view[0])
        self.update_library_empty()
        self.on_tree_select()

    def load_series_children(self, parent):
        pending = self.pending_chapters.pop(parent, None)
        if pending is None:
            return
        visible, selected = pending
        children = ttk.Treeview.get_children(self.folder_tree, parent)
        if children:
            self.folder_tree.delete(*children)
        series = self.tree_items[parent][1]
        details = self.scan_data[1][5]
        chosen = []
        for index, (path, name, _number) in enumerate(self.series_groups[series], 1):
            if path not in visible:
                continue
            chapter = Path(path)
            kind = folder_kind(name)
            item = self.folder_tree.insert(parent, 'end', text=f'{index}. {name}',
                tags=("translated",) if chapter in self.ready_chapters else (),
                values=(FOLDER_KINDS[kind], details[chapter], format_size(self.chapter_sizes[chapter]),
                        datetime.fromtimestamp(self.chapter_updates[chapter]).strftime('%Y-%m-%d %H:%M:%S'),
                        f'{self.chapter_page_counts[chapter]:,}'))
            self.tree_items[item] = (kind, chapter)
            if chapter in selected:
                chosen.append(item)
        # One call: each selection change queues a <<TreeviewSelect>> that reruns on_tree_select.
        if chosen:
            self.folder_tree.selection_add(chosen)

    def show_folder_context_menu(self, event):
        if self.folder_tree.identify_region(event.x, event.y) not in ("tree", "cell"):
            return
        item = self.folder_tree.identify_row(event.y)
        if item not in self.tree_items or not self.scan_data:
            return
        self.folder_tree.selection_set(item)
        self.folder_tree.focus(item)
        kind, path = self.tree_items[item]
        base = self.scan_data[0]
        disabled = self.manga_busy or self.translation_queue.running or path == base
        self.folder_context_menu.entryconfigure(
            0, label="刪除系列資料夾…" if kind == "series" else
            "刪除整合資料夾…" if kind == "merged" else "刪除章節資料夾…",
            state="disabled" if disabled else "normal",
            command=lambda: self.confirm_delete_folder(kind, path, base))
        for index, (target, label) in enumerate(((None, "全選所有資料夾"), ("chapter", "全選單一章節"),
                                                ("merged", "全選整合資料夾")), 1):
            available = (kind == "series" and not self.manga_busy and not self.translation_queue.running
                         and any(target is None or folder_kind(name) == target
                                 for _, name, _ in self.series_groups[path]))
            self.folder_context_menu.entryconfigure(
                index, label=label + ("（清除搜尋）" if self.search_text.get().strip() else ""),
                state="normal" if available else "disabled",
                command=lambda target=target: self.select_all_chapters(path, base, target))
        try:
            self.folder_context_menu.tk_popup(event.x_root, event.y_root)
        finally:
            self.folder_context_menu.grab_release()

    def select_all_chapters(self, series, base, kind=None):
        if (self.manga_busy or self.translation_queue.running or not self.scan_data
                or self.scan_data[0] != base or series not in self.series_groups):
            return
        if self.search_text.get().strip():
            self.search_text.set("")
            self.apply_filter()
        parent = next((item for item in self.folder_tree.get_children()
                       if self.tree_items[item] == ("series", series)), None)
        if parent is None:
            return
        children = [item for item in self.folder_tree.get_children(parent)
                    if kind is None or self.tree_items[item][0] == kind]
        self.folder_tree.item(parent, open=True)
        self.folder_tree.selection_set(children)
        self.folder_tree.focus(parent)
        self.folder_tree.see(parent)
        self.on_tree_select()

    def confirm_delete_folder(self, kind, path, base):
        if not self.source_is_current():
            return
        if (self.manga_busy or self.translation_queue.running or path == base
                or not self.scan_data or self.scan_data[0] != base):
            return
        scope = ("整個系列及其下所有章節（包含搜尋未顯示的章節）"
                 if kind == "series" else "此整合資料夾及其所有檔案"
                 if kind == "merged" else "此章節及其所有檔案")
        if not messagebox.askyesno(
                "確認移至資源回收筒",
                "將移至資源回收筒：\n{0}\n\n範圍：{1}\n成功後才會移除相關佇列項目。\n可至資源回收筒還原。確定繼續嗎？".format(path, scope),
                parent=self.root, default=messagebox.NO):
            return
        self.start_library_task("正在移至資源回收筒：{0}".format(path.name), self.delete_folder_worker,
                                (path, base), self.poll_events)

    def delete_folder_worker(self, path, base):
        try:
            logger.info("folder_delete_start path=%s root=%s", path, base)
            delete_manga_folder(path, base)
            logger.info("folder_delete_done path=%s", path)
            self.events.put(("folder_deleted", path))
        except Exception as error:
            logger.exception("folder_delete_failed path=%s", path)
            self.events.put(("folder_delete_error", path, error))

    def filter_folders(self, *_args):
        self.search_after = restart_after(self.root, self.search_after, SEARCH_DELAY, self.apply_filter)

    def apply_filter(self):
        if self.search_after is not None:
            self.root.after_cancel(self.search_after)
        self.search_after = None
        if self.scan_data:
            self.apply_scan_data(*self.scan_data)

    def selected_chapters(self, series=True):
        """Selected chapters; series=False leaves out chapters selected only through their series."""
        paths = []
        for item in self.folder_tree.selection():
            kind, path = self.tree_items[item]
            if kind == "series":
                if not series:
                    continue
                paths.extend(self.tree_items[child][1] for child in self.folder_tree.get_children(item))
            else:
                paths.append(path)
        return list(dict.fromkeys(paths))

    def add_chapter_to_queue(self, event):
        if self.folder_tree.identify_region(event.x, event.y) not in ("tree", "cell"):
            return
        item = self.tree_items.get(self.folder_tree.identify_row(event.y))
        if item and item[0] in FOLDER_KINDS:
            if not self.source_is_current():
                return "break"
            self.translation_queue.add_paths([item[1]], picked=[item[1]])
            return "break"

    def begin_chapter_drag(self, event):
        self.chapter_drag = None
        tree = self.folder_tree
        item = tree.identify_row(event.y)
        if tree.identify_region(event.x, event.y) not in ("tree", "cell") or item not in self.tree_items:
            return
        # Pressing an already selected row must not collapse a multi-selection before it is dragged.
        keep = (item in tree.selection() and not event.state & 0x0005
                and not tree.identify_element(event.x, event.y).endswith("indicator"))
        self.chapter_drag = dict(start=(event.x_root, event.y_root), item=item, keep=keep, moved=False)
        return "break" if keep else None

    def drag_chapters(self, event):
        drag = self.chapter_drag
        if not drag:
            return
        if not drag["moved"] and abs(event.x_root - drag["start"][0]) + abs(event.y_root - drag["start"][1]) < px(8):
            return "break"
        drag["moved"] = True
        self.folder_tree.configure(cursor="plus" if self.over_queue_tab(event) else "no")
        return "break"

    def drop_chapters(self, event):
        drag, self.chapter_drag = self.chapter_drag, None
        if not drag:
            return
        if not drag["moved"]:
            if drag["keep"]:
                self.folder_tree.selection_set(drag["item"])
                self.folder_tree.focus(drag["item"])
            return
        self.folder_tree.configure(cursor="")
        if self.over_queue_tab(event):
            self.translation_queue.add_selected()
        return "break"

    def over_queue_tab(self, event):
        try:
            widget = self.root.winfo_containing(event.x_root, event.y_root)
        except KeyError:  # Tk-internal windows have no tkinter wrapper
            return False
        tab = str(self.queue_tab)
        return widget is not None and (str(widget) == tab or str(widget).startswith(tab + "."))


    def shown_library_columns(self):
        return tuple(column for column, shown in self.library_columns.items() if shown.get())

    def library_columns_changed(self):
        self.folder_tree.configure(displaycolumns=self.shown_library_columns() or ())
        self._library_width = None
        self.folder_tree.event_generate("<Configure>", width=self.folder_tree.winfo_width())
        self.save_settings()

    def fit_folder_columns(self, event):
        if self.pane_zoom.animating:
            return
        width = event.width - 4
        if width < 100 or getattr(self, "_library_width", None) == width:
            return
        self._library_width = width
        font = tkfont.nametofont("TkDefaultFont", root=self.root)
        # Extra columns keep their own width and scroll sideways; the name keeps at least 100 px.
        used = 0
        for column in self.shown_library_columns():
            size = max(px(65), font.measure(LIBRARY_COLUMNS[column]) + px(16)) if column == "pages" \
                else self.folder_tree.column(column, "width")
            self.folder_tree.column(column, width=size, minwidth=size, stretch=False)
            used += size
        self.folder_tree.column("#0", width=max(px(100), width - used), minwidth=px(100), stretch=False)

    def on_tree_select(self, _event=None):
        selection = self.folder_tree.selection()
        invalid = [item for item in selection if item not in self.tree_items]
        if invalid:
            self.folder_tree.selection_remove(invalid)
            selection = self.folder_tree.selection()
        if selection and selection[0] in self.tree_items:
            item = selection[0]
            path = self.tree_items[item][1]
            values = self.folder_tree.item(item, "values")
            kind = self.tree_items[item][0]
            preview = ""
            if len(values) >= 5:
                status = "{0} 個資料夾".format(len(self.series_groups[path])) if kind == "series" else values[1]
                preview = " · ".join(filter(None, (status, "{0} 頁".format(values[4]))))
            details = [title + "：" + str(value) for title, value in zip(
                ("資料夾類型", "狀態", "資料夾大小", "更新時間", "頁數"), values) if value]
            self.folder_details.set("\n".join(filter(None, (path.name, preview, str(path), *details))))
            self.current_series.set(self.series_name(path if kind == 'series' else path.parent))
        else:
            self.folder_details.set("")
            self.current_series.set("請先選擇漫畫")
        paths = self.selected_chapters()
        self.selection_text.set("已選取 {0} 個資料夾".format(len(paths)))
        if hasattr(self, "translation_queue"):
            self.translation_queue.update_controls()

    def notify_operation(self, title, message, failed=False):
        try:
            self.translation_queue.notifications.send(
                "failed" if failed else "done", title, message, 4 if failed else 3, ("x",) if failed else ("broom",))
        except Exception:
            logger.warning("operation_notification_failed", exc_info=True)

    def confirm_cleanup(self):
        if self.manga_busy or self.translation_queue.running:
            return
        if not self.source_is_current():
            return
        value = self.base_path.get().strip()
        root = Path(value)
        if not value or not root.is_dir():
            messagebox.showwarning("警告", "請選擇有效的漫畫路徑")
            return
        output = self.komga_path.get().strip()
        if not output or not Path(output).is_dir():
            messagebox.showwarning("清理已匯出快取", "請設定 Komga 輸出路徑", parent=self.root)
            self.work_tabs.select(self.settings_tab)
            return
        if not messagebox.askyesno(
                "確認清理",
                "只清理已完整匯出且 CBZ 驗證通過的 mask / inpainted。\n未匯出、檔案已變更或驗證失敗的章節會保留。\n清理無法復原，確定繼續？"
                + self.translation_queue.extra_cleanup_text() + "\n\n" + str(root.resolve()), parent=self.root):
            return
        self.start_library_task("正在清理 mask / inpainted…", self.cleanup_worker, (
            root, output, self.translation_queue.cleanup_result.get(), self.translation_queue.remove_series.get()),
            self.poll_events)

    def cleanup_worker(self, root, output, include_result=False, remove_series=False):
        try:
            logger.info("cleanup_start path=%s result=%s series=%s", root, include_result, remove_series)
            kept = []
            folders, removed, errors = clear_work_folders(root, output, include_result, kept)
            folders -= len(kept)
            chapters_kept = len({folder.parent for folder in kept})
            series_removed = series_kept = 0
            for series in sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith(".")) if remove_series else ():
                try:
                    remove_completed_series(series, output, root)
                    series_removed += 1
                    logger.info("series_recycled path=%s", series)
                except Exception as error:
                    series_kept += 1
                    logger.info("series_kept path=%s reason=%s", series, redact(str(error)))
            logger.info("cleanup_end path=%s result=%s series_removed=%s chapters_kept=%s",
                        root, (folders, removed, errors), series_removed, chapters_kept)
            self.events.put(("cleanup_done", (folders, removed + series_removed, errors), series_removed, series_kept, chapters_kept))
        except Exception as error:
            logger.exception("cleanup_failed path=%s", root)
            self.events.put(("cleanup_error", error))

    def poll_events(self):
        try:
            self.handle_events()
        except Exception:
            # Each event here ends its task, so a failed handler must not leave the library locked.
            self.hide_scan_progress()
            self.set_manga_busy(False)
            raise

    def handle_events(self):
        done = False
        rescan = False
        touched = None  # Series to rescan after a delete; None rescans the whole library.
        while True:
            try:
                event = self.events.get_nowait()
            except queue.Empty:
                break
            if event[0] in ("folder_deleted", "folder_delete_error"):
                self.hide_scan_progress()
                if event[0] == "folder_deleted":
                    q = self.translation_queue
                    q.jobs = [job for job in q.jobs if not job.path.is_relative_to(event[1])]
                    q.changed()
                    self.scan_status_text.set("已移至資源回收筒：{0}".format(event[1]))
                else:
                    self.scan_status_text.set("移至資源回收筒失敗")
                    messagebox.showerror("移至資源回收筒失敗", f"{event[1]}\n\n{event[2]}", parent=self.root)
                done = True
                rescan = True
                # A deleted series drops out; a deleted chapter or merged folder refreshes its series.
                touched = {event[1] if event[1] in self.series_groups else event[1].parent}
            elif event[0] == "cleanup_done":
                _, (folders, removed, errors), *series = event
                series_removed, series_kept, chapters_kept = series if series else (0, 0, 0)
                summary = "已清理 {0} 個資料夾、移除 {1} 個項目".format(folders, removed)
                if series_removed:
                    summary += "\n" + "已將 {0} 部完成的作品移至資源回收筒".format(series_removed)
                if series_kept:
                    summary += "\n" + "保留 {0} 部未完成的作品；原因見紀錄：{1}".format(series_kept, log_path())
                if chapters_kept:
                    summary += "\n" + "保留 {0} 章尚未匯出的前處理資料".format(chapters_kept)
                shown = "\n".join(errors[:10])
                if len(errors) > 10:
                    shown += "\n…共 {0} 個錯誤；完整清單見紀錄：{1}".format(len(errors), log_path())
                self.hide_scan_progress()
                self.scan_status_text.set(summary)
                self.notify_operation("清理完成（含錯誤）" if errors else "清理完成",
                                      self.base_path.get() + "\n" + summary + "\n" + shown, bool(errors))
                if errors:
                    messagebox.showerror("清理完成（含錯誤）", summary + "\n\n" + shown)
                else:
                    messagebox.showinfo("清理完成", summary)
                done = True
                rescan = removed > 0
            elif event[0] == "cleanup_error":
                self.hide_scan_progress()
                self.scan_status_text.set("清理失敗")
                self.notify_operation("清理失敗", f"{self.base_path.get()}\n{event[1]}", True)
                messagebox.showerror("清理失敗", str(event[1]))
                done = True
        if done:
            self.set_manga_busy(False)
            if rescan:
                self.refresh_series(touched) if touched else self.load_folders()
        else:
            self.root.after(50, self.poll_events)


if __name__ == "__main__":
    instance = None
    try:
        if os.name == "nt":
            from app_instance import AppInstance
            instance = AppInstance(settings_path())
            if not instance.acquire():
                instance.activate_existing()
                sys.exit(0)
        configure_logging()
        logger.info("application_start executable=%s", sys.executable)
        import bt_adapter
        bt_adapter.release()  # Junctions a crash or an older version left in the temp folder.
        if os.name == "nt":
            try:
                # System-aware DPI lets Tk draw sharp text; ui_theme.px scales the fixed layout sizes.
                ctypes.windll.shcore.SetProcessDpiAwareness(1)
            except (AttributeError, OSError):
                pass
        root = tk.Tk()
        app = FileAggregatorApp(root)
        if app.window_size is None:
            root.geometry(f"{min(px(1280), root.winfo_screenwidth())}x{min(px(820), root.winfo_screenheight())}")
        if instance is not None:
            instance.register_window(root)
        root.mainloop()
    except Exception as error:
        logger.exception("application_failed")
        try:
            messagebox.showerror("Comic sorting 錯誤", str(error))
        except Exception:
            pass
    finally:
        if instance is not None:
            instance.close()
