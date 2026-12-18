"""Queue controls; background work lives in queue_worker and filesystem work in comic_core."""
from collections import Counter
from pathlib import Path
from datetime import datetime, timedelta
import math
import sqlite3
import uuid
import webbrowser
import queue
import threading
import time
import subprocess
import os
import tkinter as tk
from tkinter import filedialog, messagebox, ttk, font as tkfont
from ui_interactions import bind_search_shortcuts, bind_table_shortcuts, copy_manga_names, details_text

from queue_worker import BT_STAGES, Job, translator_command
from queue_parallel import run_queue
from app_logging import logger, log_path, redact
from ui_theme import SEARCH_DELAY, TreeTooltip, autohide, px, restart_after
from comic_core import FOLDER_KINDS, folder_kind, image_files, image_count, load_json, save_json
from queue_history import HistoryWindow, elapsed_text, save_run
from queue_errors import error_info, error_summary
from ntfy_notifications import NtfyNotifications
from queue_start_dialog import QueueStartDialog
from queue_schedule import QueueSchedule
from queue_markers import READY, MARKER, prepared, invalidate_translated
from queue_worker import action_for
import codex_accounts


ACTIONS = {"translate": "翻譯", "export": "匯出", "cleanup": "清理"}
WORKFLOWS = {"parallel": "前處理與翻譯並行", "prepare": "只跑前處理", "translate": "只翻譯已前處理"}
START_TEXT = {"parallel": "開始執行", "prepare": "開始前處理", "translate": "開始翻譯"}
MAX_TRANSLATE_WORKERS = 3  # 5 BTs on one account drew constant Codex request failures (2026-12-17); 3 did not.
STATUSES = {"pending": "待執行", "running": "執行中", "done": "完成",
            "prepared": "待翻譯", "skipped": "已略過",
            "done_warning": "完成需檢查",
            "failed": "失敗", "cancelled": "已停止", "blocked": "未執行"}



def clock_text(timestamp):
    """Short local time for notifications: HH:MM today, MM-DD HH:MM otherwise."""
    try:
        moment = datetime.fromisoformat(timestamp)
    except (TypeError, ValueError):
        return '—'
    return moment.strftime('%H:%M' if moment.date() == datetime.now(moment.tzinfo).date() else '%m-%d %H:%M')

def run_outcome(statuses, stopped, failure):
    """History status and closing message of a finished run; a worker crash outranks a manual stop."""
    if failure:
        return 'failed', "佇列異常中止：" + failure
    if stopped:
        return 'cancelled', "佇列已停止"
    clean = all(status in ('done', 'prepared', 'skipped') for status in statuses)
    return ('done' if clean else 'done_warning'), "佇列結束，請查看各項狀態"


class TranslationQueue:
    def __init__(self, app, settings):
        self.app = app
        # Fixed window parts, read once; app is still used for live state (busy, paths, settings).
        self.root, self.queue_tab, self.settings_tab = app.root, app.queue_tab, app.settings_tab
        self.jobs = []
        self.active_jobs = ()
        self.events = queue.Queue()
        self.count_cache = {}
        # Paths whose scan page count may be stale; the library keeps showing its own scan result.
        self.recount = set()
        self.count_results = queue.Queue()
        self.counting = False
        self.count_generation = 0
        self.count_after = None
        app.root.bind("<Destroy>", self.close_counts, add="+")
        self.stop = threading.Event()
        self.pause_requested = threading.Event()
        self.paused_at = None
        self.running = False
        self.started_at = None
        self.history_run = None
        self.history_window = None
        self.failure = None  # Message of a worker crash in the current run; distinguishes it from a manual stop.
        self.history_save_failed = False
        self.notified_jobs = set()
        self.notified_run = None
        self.stage_times = {}
        self.phase_jobs = {}
        self.editor = None
        self.controls = []
        default = settings.get("bt_path", "")
        self.installation = tk.StringVar(value=settings.get("bt_path", default))
        self.config = tk.StringVar(value=settings.get("bt_config", str(Path(default) / "config" / "config.json") if default else ""))
        self.python = tk.StringVar(value=settings.get("bt_python", ""))
        self.workflow = tk.StringVar(value=WORKFLOWS.get(settings.get("bt_workflow"), WORKFLOWS["parallel"]))
        self.export = tk.BooleanVar(value=settings.get("bt_export", False))
        self.cleanup = tk.BooleanVar(value=settings.get("bt_cleanup", False) and self.export.get())
        self.cleanup_result = tk.BooleanVar(value=settings.get("bt_cleanup_result") is True and self.cleanup.get())
        self.remove_series = tk.BooleanVar(value=settings.get("bt_remove_series") is True and self.export.get())
        self.open_after_completion = tk.BooleanVar(value=settings.get("bt_open_after_completion") is True)
        self.quota_resume_hours = tk.StringVar(value=str(settings.get("bt_quota_resume_hours", 5)))
        self.translate_workers = tk.StringVar(value=str(settings.get("bt_translate_workers", 1)))
        self.translate_worker_count()  # Log and reset an invalid stored value once.
        self.accounts = {"": "BT 設定檔中的帳號"}  # account folder -> label; "" is the BT config's own folder
        for item in settings.get("bt_accounts", []):
            if isinstance(item, dict) and isinstance(item.get("dir"), str) and item["dir"]:
                self.accounts[item["dir"]] = str(item.get("name") or Path(item["dir"]).name)
        active = settings.get("bt_active_account", "")
        self.active_account = self.run_account = active if active in self.accounts else ""
        limits = settings.get("bt_account_limits")
        self.account_limits = {key: value for key, value in limits.items()
                               if key in self.accounts and isinstance(value, str)} if isinstance(limits, dict) else {}
        self.account_busy = False
        self.build_settings_panel(settings)
        self.build_queue_panel()
        self.restore_jobs(settings.get("bt_jobs", []))
        self.render()
        self.update_controls()

    def build_settings_panel(self, settings):
        app = self.app
        self.steps_box = ttk.LabelFrame(self.settings_tab, text="處理步驟", padding=px(8))
        # First in the settings tab: it is the setting changed most often.
        self.steps_box.pack(fill="x", padx=px(8), pady=px(8, 0), before=self.settings_tab.winfo_children()[0])
        config_box = ttk.LabelFrame(self.settings_tab, text="BallonsTranslator", padding=px(8))
        config_box.pack(fill="x", padx=px(8), pady=px(0, 8))
        for title, variable, directory in (("安裝路徑", self.installation, True),
                                          ("設定檔", self.config, False),
                                          ("Python（空白使用內附環境）", self.python, False)):
            row = ttk.Frame(config_box)
            row.pack(fill="x", pady=px(2))
            ttk.Label(row, text=title).pack(anchor="w")
            field = ttk.Frame(row)
            field.pack(fill="x")
            entry = ttk.Entry(field, textvariable=variable, width=8)
            entry.bind("<FocusOut>", lambda _event: self.app.save_settings())
            self.controls.append(entry)
            self.button(field, "瀏覽", lambda v=variable, d=directory: self.browse(v, d)).pack_configure(side="right")
            entry.pack(side="left", fill="x", expand=True)
        settings_actions = ttk.Frame(config_box)
        settings_actions.pack(fill="x", pady=px(6, 0))
        self.button(settings_actions, "開啟原生設定介面", self.open_settings)
        self.button(settings_actions, "開啟紀錄資料夾", self.open_logs)
        advanced = ttk.LabelFrame(self.settings_tab, text="進階", padding=px(8))
        advanced.pack(fill="x", padx=px(8), pady=px(0, 8))
        self.workflow_group = ttk.Frame(advanced)
        self.workflow_group.pack(fill="x")
        ttk.Label(self.workflow_group, text="流程").pack(side="left", padx=px(0, 8))
        self.workflow_choice = ttk.Menubutton(self.workflow_group, textvariable=self.workflow)
        self.workflow_choice.pack(side="left", padx=px(4, 0))
        self.workflow_menu = tk.Menu(self.workflow_choice, tearoff=False)
        for label in WORKFLOWS.values():
            self.workflow_menu.add_radiobutton(label=label, value=label, variable=self.workflow,
                                               command=self.workflow_changed)
        self.workflow_choice.configure(menu=self.workflow_menu)
        resume = ttk.Frame(advanced)
        resume.pack(fill="x", pady=px(6, 0))
        ttk.Label(resume, text="額度用完後自動續跑").pack(side="left", padx=px(0, 8))
        hours = ttk.Spinbox(resume, from_=0, to=168, increment=0.5, textvariable=self.quota_resume_hours, width=6)
        hours.pack(side="left")
        hours.bind("<FocusOut>", lambda _event: self.app.save_settings())
        self.controls.append(hours)
        ttk.Label(resume, text="小時後（0 為關閉）").pack(side="left", padx=px(4, 0))
        workers = ttk.Frame(advanced)
        workers.pack(fill="x", pady=px(6, 0))
        ttk.Label(workers, text="翻譯同時處理章節數").pack(side="left", padx=px(0, 8))
        count = ttk.Spinbox(workers, from_=1, to=MAX_TRANSLATE_WORKERS, increment=1,
                            textvariable=self.translate_workers, width=4)
        count.pack(side="left")
        count.bind("<FocusOut>", lambda _event: self.app.save_settings())
        self.controls.append(count)
        ttk.Label(advanced, wraplength=px(360), justify="left",
                  text="用於「前處理與翻譯並行」與「只翻譯已前處理」；每章各開一個 BallonsTranslator。"
                       "多開會讓額度用得更快；各程式間隔數秒啟動，仍可能同時更新 Codex 登入而需要重新登入。"
                  ).pack(fill="x", pady=px(2, 0))
        self.build_accounts_panel()
        self.notifications = NtfyNotifications(app, settings)
        self.scheduler = QueueSchedule(self)

    def build_accounts_panel(self):
        # A tab of its own: the settings tab has no room left and does not scroll.
        tab = self.accounts_tab = ttk.Frame(self.app.work_tabs)
        self.app.work_tabs.add(tab, text="Codex 帳號")
        box = ttk.LabelFrame(tab, text="Codex 帳號", padding=px(8))
        box.pack(fill="x", padx=px(8), pady=px(8))
        ttk.Label(box, wraplength=px(560), justify="left", style="Muted.TLabel",
                  text="額度用完時，自動換下一個可用帳號並立即續跑；用完的帳號等「額度用完後自動續跑」"
                       "的時數（設 0 時為 5 小時）後才再使用。").pack(fill="x")
        self.account_tree = ttk.Treeview(box, columns=("status",), height=6, selectmode="browse")
        self.account_tree.heading("#0", text="帳號")
        self.account_tree.heading("status", text="狀態")
        self.account_tree.column("status", width=px(240), stretch=False)
        self.account_tree.pack(fill="x", pady=px(4))
        row = ttk.Frame(box)
        row.pack(fill="x")
        self.account_buttons = (self.button(row, "新增帳號（登入）", self.add_account),
                                self.button(row, "設為使用中", self.use_account),
                                self.button(row, "移除", self.remove_account))
        self.account_message = tk.StringVar()
        ttk.Label(box, textvariable=self.account_message, wraplength=px(560), justify="left").pack(fill="x", pady=px(4, 0))
        self.render_accounts()

    def account_path(self, folder):
        return Path(folder) if folder else Path(self.config.get()).resolve().parent

    def usable_account(self, folder):
        return codex_accounts.signed_in(self.account_path(folder))

    def render_accounts(self):
        now = datetime.now()
        # A finished quota wait is dropped, and the table redraws when the next one ends.
        for folder in [key for key, value in self.account_limits.items()
                       if value != codex_accounts.RELOGIN and codex_accounts.available(self.account_limits, key, now)]:
            del self.account_limits[folder]
        if getattr(self, "account_after", None):
            self.root.after_cancel(self.account_after)
        waits = [datetime.fromisoformat(value) for value in self.account_limits.values()
                 if value != codex_accounts.RELOGIN]
        self.account_after = (self.root.after(int((min(waits) - now).total_seconds() * 1000) + 1000,
                                              self.render_accounts) if waits else None)
        self.account_tree.delete(*self.account_tree.get_children())
        for folder, name in self.accounts.items():
            status = ["使用中"] if folder == self.active_account else []
            if not self.usable_account(folder):
                status.append("未登入")
            elif self.account_limits.get(folder) == codex_accounts.RELOGIN:
                status.append("登入失效，請重新登入後再設為使用中")
            elif not codex_accounts.available(self.account_limits, folder, now):
                until = datetime.fromisoformat(self.account_limits[folder])
                status.append("額度用完，{0} 後可用".format(until.strftime("%m-%d %H:%M")))
            self.account_tree.insert("", "end", iid="account:" + folder, text=name,
                                     values=("｜".join(status) or "可用",))

    def selected_account(self):
        selection = self.account_tree.selection()
        return selection[0][len("account:"):] if selection else None

    def account_task(self, work, done, message):
        """Run a BT account helper off the UI thread; `done` gets the result or the error."""
        self.account_busy = True
        self.account_message.set(message)
        self.update_controls()
        result = []

        def run():
            try:
                result.append((work(), None))
            except Exception as error:
                logger.exception("codex_account_task_failed")
                result.append((None, error))

        def poll():
            if not result:
                self.root.after(200, poll)
                return
            self.account_busy = False
            done(*result[0])
            self.render_accounts()
            self.update_controls()
            self.app.save_settings()

        threading.Thread(target=run, daemon=True).start()
        self.root.after(200, poll)

    def add_account(self):
        if self.account_busy or not self.app.save_settings():
            return
        installation, python, config = self.installation.get(), self.python.get(), self.config.get()
        folder = codex_accounts.new_folder(config)
        known = set(list(self.accounts.values())[1:])

        def work():
            label = codex_accounts.run(installation, python, "login", folder, webbrowser.open)
            if label in known:
                codex_accounts.remove(installation, python, folder)
                raise ValueError("此帳號已在清單中：" + label)
            return label

        def done(label, error):
            if error is not None:
                import shutil
                shutil.rmtree(folder, ignore_errors=True)
                self.account_message.set("登入失敗：" + redact(str(error)))
                return
            self.accounts[str(folder)] = label or folder.name
            self.account_message.set("已新增：" + self.accounts[str(folder)])

        self.account_task(work, done, "請在開啟的瀏覽器完成 ChatGPT 登入（3 分鐘內）…")

    def use_account(self):
        folder = self.selected_account()
        if folder is None:
            self.account_message.set("請先選擇帳號")
            return
        self.active_account = folder
        # Choosing it again says it was signed in again, or that its quota is back.
        self.account_limits.pop(folder, None)
        self.account_message.set("使用中：" + self.accounts[folder]
                                 + ("" if self.usable_account(folder) else "（尚未登入）"))
        self.render_accounts()
        self.app.save_settings()

    def remove_account(self):
        folder = self.selected_account()
        if not folder:
            self.account_message.set("請選擇要移除的帳號；BT 設定檔中的帳號請在 BT 原生介面登出" if folder == "" else "請先選擇帳號")
            return
        if not messagebox.askyesno("移除帳號", "登出並移除「{0}」？".format(self.accounts[folder]), parent=self.root):
            return
        installation, python = self.installation.get(), self.python.get()

        def done(_result, error):
            if error is not None and Path(folder).exists():
                self.account_message.set("移除失敗：" + redact(str(error)))
                return
            del self.accounts[folder]
            self.account_limits.pop(folder, None)
            if self.active_account == folder:
                self.active_account = ""
            self.account_message.set("已移除")

        self.account_task(lambda: codex_accounts.remove(installation, python, folder), done, "正在登出…")

    def build_queue_panel(self):
        app = self.app
        box = ttk.Frame(self.queue_tab, padding=px(8))
        box.pack(fill="both", expand=True)
        app.build_enqueue_panel(box)
        self.build_step_switches()
        # Menu-only commands; update_controls fills action_states and menus read it when opened.
        self.actions = {}
        self.action_states = {}
        self.menu_states = []
        self.build_options_menu(app.enqueue_header)
        footer = ttk.Frame(box)
        footer.pack(side="bottom", fill="x")
        self.build_search_row(box)
        copy_paths = self.build_queue_tree(box)
        self.build_footer(footer, copy_paths)

    def idle_state(self):
        return "disabled" if self.running or self.app.manga_busy else "normal"

    def build_step_switches(self):
        """Visible step switches: what happens after a chapter is translated."""
        app = self.app
        self.step_buttons = {}
        for key, text, variable in (("export", "匯出 CBZ", self.export), ("webp", "轉成 WebP", app.export_webp),
                                    ("upload", "上傳 GCS", app.gcs_upload.auto), ("cleanup", "清理快取", self.cleanup),
                                    ("cleanup_result", "連同 result", self.cleanup_result),
                                    ("remove_series", "整部完成後移除作品", self.remove_series)):
            button = ttk.Checkbutton(self.steps_box, text=text, variable=variable,
                                     command=self.output_options_changed)
            button.grid(row=len(self.step_buttons) // 3, column=len(self.step_buttons) % 3, sticky="w", padx=px(0, 12))
            self.step_buttons[key] = button

        def reflow_steps(event):
            widest = max(button.winfo_reqwidth() for button in self.step_buttons.values()) + px(12)
            columns = max(1, min(3, event.width // widest))
            for index, button in enumerate(self.step_buttons.values()):
                button.grid_configure(row=index // columns, column=index % columns)
        self.steps_box.bind("<Configure>", reflow_steps)

    def build_options_menu(self, row):
        options = ttk.Menubutton(row, text="選項")
        options.pack(side="right")
        options_menu = tk.Menu(options, tearoff=False)
        options_menu.configure(postcommand=lambda: self.sync_menu(options_menu))
        options_menu.add_checkbutton(label="完成後開啟資料夾", variable=self.open_after_completion,
                                     command=self.output_options_changed)
        options_menu.add_separator()
        options_menu.add_command(label="加入指定路徑", command=self.add_directory)
        options.configure(menu=options_menu)
        self.options_menu = options_menu
        self.controls.append(options)

    def build_search_row(self, box):
        search_row = ttk.Frame(box)
        search_row.pack(fill="x", pady=px(4, 0))
        ttk.Label(search_row, text="搜尋").pack(side="left", padx=px(0, 6))
        self.search = tk.StringVar()
        self.search_after = None
        self.search_entry = ttk.Entry(search_row, textvariable=self.search)
        self.search_entry.pack(side="left", fill="x", expand=True)
        self.search_entry.configure(width=8)
        ttk.Button(search_row, text="清除", width=0, command=lambda: self.search.set("")).pack(side="left", padx=px(4))
        self.search_count = tk.StringVar()
        ttk.Label(search_row, textvariable=self.search_count).pack(side="left")

    def build_queue_tree(self, box):
        """The queue table, its selection details and its right-click menu; returns the copy-paths command."""
        tree_frame = ttk.Frame(box)
        tree_frame.pack(fill="both", expand=True, pady=px(4))
        self.tree = ttk.Treeview(tree_frame, columns=("kind", "action", "pages", "status", "error_reason"), show="tree headings", height=3)
        for column, text in (("#0", "漫畫 / 章節"), ("kind", "資料夾類型"), ("action", "動作"), ("pages", "翻譯頁數"),
                             ("status", "狀態"), ("error_reason", "錯誤原因")):
            self.tree.heading(column, text=text)
        self.tree.column("#0", width=px(340), minwidth=px(40), stretch=False)
        self.tree.column("kind", width=px(110), stretch=False)
        self.tree.column("action", width=px(85), stretch=False)
        self.tree.column("pages", width=px(120), stretch=False)
        self.tree.column("status", width=px(110), stretch=False)
        for status, color in (("failed", "#b42318"), ("blocked", "#b42318"),
                              ("done", "#166534"), ("done_warning", "#92400e")):
            self.tree.tag_configure(status, foreground=color)
        self.tree.column("error_reason", width=px(220), minwidth=px(40), stretch=False)
        vertical = ttk.Scrollbar(tree_frame, command=self.tree.yview)
        horizontal = ttk.Scrollbar(tree_frame, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=vertical.set, xscrollcommand=autohide(horizontal))
        self.tooltip = TreeTooltip(self.tree)
        self.tree.grid(row=0, column=0, sticky="nsew")
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal.grid(row=1, column=0, sticky="ew")
        tree_frame.rowconfigure(0, weight=1)
        tree_frame.columnconfigure(0, weight=1)
        self.selection_details = tk.StringVar()
        _details, self.selection_label = details_text(tree_frame, self.selection_details,
                                                      row=2, column=0, columnspan=2, sticky="ew", pady=px(4, 0))
        self.tree.bind("<Configure>", self.fit_columns)
        self.tree.bind("<Double-1>", self.show_details)
        self.tree.bind("<<TreeviewSelect>>", lambda _event: self.update_controls())
        self.search.trace_add("write", lambda *_args: self.filter_jobs())
        copy_paths = bind_table_shortcuts(self.tree, self.selected_paths)
        bind_search_shortcuts(self.search_entry, self.search, self.apply_queue_filter, self.tree)
        self.context_menu = tk.Menu(self.tree, tearoff=False)
        self.menu_entry(self.context_menu, "移除佇列項目", lambda: self.remove(confirm=True), self.idle_state)
        self.tree.bind("<Button-3>", self.show_context_menu)
        return copy_paths

    def build_footer(self, footer, copy_paths):
        """Run buttons, operations menu, progress, elapsed time and the View menu."""
        row = ttk.Frame(footer)
        row.pack(fill="x")
        details_row = ttk.Frame(footer)
        self.actions.update({"移除選取": self.remove, "上移": lambda: self.move(-1),
                             "下移": lambda: self.move(1),
                             "移到最上": lambda: self.move(-1, to_edge=True),
                             "移到最下": lambda: self.move(1, to_edge=True), "重試": self.retry, "重新翻譯": self.retranslate,
                             "強制重新匯出": self.force_export,
                             "清除已完成": self.clear_completed, "取消選取": self.clear_selection})
        self.operations_button = ttk.Menubutton(details_row, text="操作")
        self.operations_button.pack(side="left")
        self.operations_menu = tk.Menu(self.operations_button, tearoff=False)
        for group in (("上移", "下移", "移到最上", "移到最下"), ("重試", "重新翻譯", "強制重新匯出"),
                      ("移除選取", "清除已完成", "取消選取")):
            for label in group:
                self.action_entry(self.operations_menu, label)
            self.operations_menu.add_separator()
        self.menu_entry(self.operations_menu, "排程啟動", self.scheduler.show, lambda: "normal")
        self.menu_entry(self.operations_menu, "調整範圍與順序…", lambda: self.start(configure=True), self.idle_state)
        self.operations_menu.configure(postcommand=lambda: self.sync_menu(self.operations_menu))
        self.operations_button.configure(menu=self.operations_menu)

        for label in ("重試", "上移", "下移", "移到最上", "移到最下", "重新翻譯", "強制重新匯出"):
            self.action_entry(self.context_menu, label)
        self.context_menu.add_separator()
        self.context_menu.add_command(label="複製完整路徑", accelerator="Ctrl+C", command=copy_paths)
        self.start_button = self.button(row, "開始執行", self.start)
        self.start_button.configure(style="Accent.TButton")


        self.menu_entry(self.context_menu, "執行選取項目", self.start,
                        lambda: "normal" if self.idle_state() == "normal" and self.start_targets() else "disabled")
        self.run_menu_index = self.context_menu.index("end")
        self.context_menu.add_command(label="取消選取", command=self.clear_selection)
        self.context_menu.add_command(label="複製漫畫名稱", command=lambda: copy_manga_names(
            self.tree, (path.parent for path in self.selected_paths())))
        # One button: the first press pauses after the current chapter, the second stops at once.
        self.stop_button = ttk.Button(row, text="停止", command=self.press_stop, width=0)
        self.stop_button.pack(side="left", padx=px(2))
        self.action_entry(self.context_menu, "清除已完成")
        self.summary = tk.StringVar()
        self.summary_preview = tk.StringVar()
        summary_label = ttk.Label(footer, textvariable=self.summary_preview, wraplength=px(650), style="Muted.TLabel")
        summary_label.pack(fill="x", pady=px(2, 0))
        summary_label.bind("<Configure>", lambda event: summary_label.configure(wraplength=event.width)
                           if event.width > 100 and not self.app.pane_zoom.animating else None)
        self.total = ttk.Progressbar(footer)
        self.total.pack(fill="x")
        self.label = tk.StringVar(value="BallonsTranslator：待命")
        self.stage = ttk.Progressbar(footer)
        elapsed_row = ttk.Frame(footer)
        elapsed_row.pack(fill="x", pady=px(2, 0))
        details_row.pack(fill="x")
        progress_grid = ttk.Frame(footer)
        progress_grid.pack(fill="x", pady=px(4, 0), before=details_row)
        stage_label = ttk.Label(elapsed_row, textvariable=self.label, width=1, wraplength=px(300))
        stage_label.pack(side="left", fill="x", expand=True, padx=px(0, 8))
        stage_label.bind("<Configure>", lambda event: stage_label.configure(wraplength=event.width)
                         if event.width > 100 and not self.app.pane_zoom.animating else None)
        self.resize_widgets = (self.tree, summary_label, stage_label)  # Re-measured after a zoom settles.
        self.build_stage_progress(progress_grid)
        self.reset_bt_progress()
        self.elapsed_label = tk.StringVar(value='00:00:00')
        ttk.Label(elapsed_row, text="本次耗時" + "：").pack(side="left")
        ttk.Label(elapsed_row, textvariable=self.elapsed_label).pack(side="left")
        self.history_button = ttk.Button(details_row, text="歷史紀錄", command=self.open_history, width=0)
        self.zoom_button = ttk.Button(details_row, text="放大佇列", command=self.toggle_zoom, width=0)
        self.navigation_buttons = (self.operations_button, self.history_button, self.zoom_button)
        self.footer_buttons = (self.start_button, self.stop_button)
        for button in (*self.footer_buttons, self.operations_button):
            button.pack_forget()

    def build_stage_progress(self, progress_grid):
        progress_grid.columnconfigure(2, weight=1)
        self.progress_grid = progress_grid
        self.worker_rows = []
        self.bt_bars = {}
        self.bt_labels = {}
        self.bt_progress = {}
        self.bt_elapsed = {}
        self.bt_terminal = {}
        self.bt_job_indices = {}
        self.time_labels = {}
        for row, name in enumerate(BT_STAGES):
            ttk.Label(progress_grid, text=name).grid(row=row, column=0, sticky="w", padx=px(0, 8))
            self.bt_bars[name] = ttk.Progressbar(progress_grid, length=px(60))
            self.bt_bars[name].grid(row=row, column=1, sticky="ew", pady=px(2), padx=px(0, 8))
            self.bt_labels[name] = tk.StringVar()
            detail = ttk.Label(progress_grid, textvariable=self.bt_labels[name], width=1,
                               wraplength=px(500), style="Muted.TLabel")
            detail.grid(row=row, column=2, sticky="ew")
            detail.bind("<Configure>", lambda event, label=detail: label.configure(wraplength=event.width)
                        if event.width > 100 and not self.app.pane_zoom.animating else None)
            self.time_labels[name] = tk.StringVar(value="累計 —")
            ttk.Label(progress_grid, textvariable=self.time_labels[name], style="Muted.TLabel").grid(
                row=row, column=3, sticky="e", padx=px(8, 0))

    def show_worker_rows(self, count):
        """A progress row per BallonsTranslator when several chapters translate at once."""
        for row in self.worker_rows:
            for widget in row["widgets"]:
                widget.destroy()
        self.worker_rows = []
        for slot in range(count if count > 1 else 0):
            text = tk.StringVar(value="待命")
            label = ttk.Label(self.progress_grid, text=f"　#{slot + 1}")
            bar = ttk.Progressbar(self.progress_grid, length=px(60))
            detail = ttk.Label(self.progress_grid, textvariable=text, width=1, style="Muted.TLabel")
            row = len(BT_STAGES) + slot
            label.grid(row=row, column=0, sticky="w", padx=px(0, 8))
            bar.grid(row=row, column=1, sticky="ew", pady=px(2), padx=px(0, 8))
            detail.grid(row=row, column=2, columnspan=2, sticky="ew")
            self.worker_rows.append(dict(widgets=(label, bar, detail), bar=bar, text=text, index=None, busy=False))
        self.show_bt_progress("Translation")

    def update_worker(self, slot, event):
        row = self.worker_rows[slot]
        if event[0] == "status":
            index, status = event[1:3]
            if status == "running":
                row.update(index=index, busy=True)
                row["bar"].configure(value=0)
            elif row["index"] != index:
                return  # The previous chapter's export finished after this worker moved on.
            else:
                row["busy"] = False
            job = self.active_jobs[index]
            state = (("翻譯中" if job.action == "translate" else ACTIONS[job.action] + "中")
                     if row["busy"] else STATUSES[status])
            row["text"].set(f"{job.path.name}｜{state}")
            self.phase_jobs["translate"] = "、".join(self.active_jobs[r["index"]].path.name
                                                     for r in self.worker_rows if r["busy"]) or "—"
            self.show_phase_label()
            self.show_bt_progress("Translation")
        elif event[0] == "bt_reset":
            row["bar"].configure(value=0)
        elif event[0] == "bt_progress" and row["index"] is not None:
            _, _, percent, current, total, eta = event
            row["bar"].configure(value=percent)
            if eta and all(part.isdigit() for part in eta.split(':')):
                eta = elapsed_text(sum(int(part) * 60 ** power for power, part in enumerate(reversed(eta.split(':')))))
            pages = f"{current:,}/{total:,} 頁" if current is not None and total else f"{percent}%"
            row["text"].set("｜".join(filter(None, (self.active_jobs[row["index"]].path.name, pages,
                                                    eta and "剩餘 " + eta))))

    def toggle_zoom(self):
        self.app.pane_zoom.toggle()
        self.sync_zoom_button()

    def sync_zoom_button(self):
        self.zoom_button.configure(text="還原佇列大小" if self.app.pane_zoom.zoomed else "放大佇列")

    def restore_jobs(self, records):
        for record in records if isinstance(records, list) else []:
            if (not isinstance(record, dict) or record.get("action") not in ACTIONS
                    or not isinstance(record.get("path"), str) or not record["path"].strip()):
                continue
            status = record.get("status", "pending")
            error = str(record.get("error", ""))
            if status == "running":
                status, error = "cancelled", "上次執行中斷，請確認結果後重試"
            elif status not in STATUSES:
                status = "pending"
            self.jobs.append(Job(Path(record["path"]).resolve(), record["action"], status, error))

    def open_history(self):
        if self.history_window and self.history_window.winfo_exists():
            self.history_window.refresh()
            self.history_window.deiconify()
            self.history_window.lift()
        else:
            self.history_window = HistoryWindow(self.root, self.app.history_path, ACTIONS, STATUSES)

    def save_history(self, refresh=True):
        if self.history_run is None:
            return True
        record = self.history_run
        record['saved_at'] = datetime.now().astimezone().isoformat(timespec='seconds')
        if refresh:
            stages = {}
            for (index, stage), value in self.stage_times.items():
                stages.setdefault(index, {})[stage] = value
            for index, (job, saved) in enumerate(zip(self.active_jobs, record['jobs'])):
                saved.update(status=job.status, error=job.error, stage_seconds=stages.get(index, {}))
        try:
            save_run(self.app.history_path, record)
        except (OSError, sqlite3.Error, ValueError) as error:
            logger.exception("queue_history_save_failed path=%s", self.app.history_path)
            self.stop.set()
            if not self.history_save_failed:
                messagebox.showerror("歷史紀錄儲存失敗",
                                     "已要求停止佇列；請檢查歷史檔寫入權限及磁碟空間後重試。\n{0}\n\n{1}".format(self.app.history_path, error))
            self.history_save_failed = True
            return False
        self.history_save_failed = False
        return True

    def menu_entry(self, menu, label, command, state):
        """Add a command whose state is re-evaluated each time the menu opens."""
        menu.add_command(label=label, command=command)
        self.menu_states.append((menu, menu.index("end"), state))

    def action_entry(self, menu, label):
        self.menu_entry(menu, label, lambda: self.run_action(label),
                        lambda: self.action_states.get(label, "disabled"))

    def run_action(self, label):
        """Run a menu action only while update_controls allows it."""
        self.update_controls()
        if self.action_states.get(label) == "normal":
            self.actions[label]()

    def sync_menu(self, menu):
        for owner, index, state in self.menu_states:
            if owner is menu:
                owner.entryconfigure(index, state=state())

    def button(self, parent, text, command):
        button = ttk.Button(parent, text=text, command=command, width=0)
        button.pack(side="left", padx=px(2))
        self.controls.append(button)
        return button

    def resume_hours(self):
        """Hours to wait before resuming a run the quota stopped; 0 turns it off, unreadable input keeps 5."""
        try:
            hours = float(self.quota_resume_hours.get())
        except ValueError:
            return 5
        return min(max(hours, 0), 168) if math.isfinite(hours) else 5

    def translate_worker_count(self):
        """Chapters translated at once; an invalid value falls back to 1 with a warning."""
        text = self.translate_workers.get()
        try:
            count = int(str(text).strip())
        except ValueError:
            count = 0
        if 1 <= count <= MAX_TRANSLATE_WORKERS:
            return count
        # A count saved under the old, higher limit keeps working at the new limit.
        reset = MAX_TRANSLATE_WORKERS if count > MAX_TRANSLATE_WORKERS else 1
        logger.warning("translate_workers_invalid value=%r reset=%s", text, reset)
        self.translate_workers.set(str(reset))
        return reset

    def settings(self):
        return dict(bt_path=self.installation.get(), bt_config=self.config.get(),
                    bt_workflow=self.workflow_mode(), bt_translate_workers=self.translate_worker_count(),
                    bt_python=self.python.get(), bt_export=self.export.get(), bt_cleanup=self.cleanup.get(),
                    bt_cleanup_result=self.cleanup_result.get(), bt_remove_series=self.remove_series.get(),
                    bt_open_after_completion=self.open_after_completion.get(),
                    bt_quota_resume_hours=self.resume_hours(),
                    bt_accounts=[dict(dir=folder, name=name) for folder, name in self.accounts.items() if folder],
                    bt_active_account=self.active_account, bt_account_limits=dict(self.account_limits),
                    bt_jobs=[dict(path=str(job.path), action=job.action, status=job.status, error=job.error)
                             for job in self.jobs], **self.notifications.settings())


    def output_options_changed(self):
        if not self.export.get():
            self.cleanup.set(False)
            self.remove_series.set(False)
        if not self.cleanup.get():
            self.cleanup_result.set(False)
        self.sync_steps(self.running or self.app.manga_busy)
        self.app.save_settings()

    def sync_steps(self, busy):
        """Steps after export only apply when exporting; result removal is part of cleanup."""
        needs = {"webp": self.export, "upload": self.export, "cleanup": self.export,
                 "remove_series": self.export, "cleanup_result": self.cleanup}
        for key, button in self.step_buttons.items():
            enabled = not busy and (key not in needs or needs[key].get())
            button.configure(state="normal" if enabled else "disabled")

    def notify_job(self, index):
        job = self.active_jobs[index]
        if index in self.notified_jobs or job.status not in ('done', 'done_warning', 'failed'):
            return
        self.notified_jobs.add(index)
        record = self.history_run['jobs'][index]
        name = f'{job.path.parent.name} / {job.path.name}'
        title, tag = {'done': ('完成', 'white_check_mark'), 'done_warning': ('完成（有異常）', 'warning'),
                      'failed': ('失敗', 'x')}[job.status]
        pages = self.count_cache.get(job.path)
        facts = [ACTIONS[job.action], '耗時 ' + elapsed_text(record.get('elapsed_seconds'))]
        if isinstance(pages, int):
            facts.append(f'{pages} 頁')
        lines = ['｜'.join(facts)]
        code, reason = error_info(job.status, job.error)
        if code:
            lines.append(reason)
        lines.append('完成於 ' + clock_text(record.get('finished_at')))
        failed = job.status != 'done'
        self.notifications.send('failed' if failed else 'success', f'{title}：{name}',
                                '\n'.join(lines), 4 if failed else 3, (tag,))

    def notify_run(self):
        record = self.history_run
        if record is None or record['id'] == self.notified_run:
            return
        self.notified_run = record['id']
        jobs = self.active_jobs
        counts = {status: sum(job.status == status for job in jobs) for status in STATUSES}
        done = counts['done'] + counts['done_warning']
        title, tag = {'done': (f'佇列完成：{done}/{len(jobs)} 項', 'tada'),
                      'done_warning': (f'佇列結束：{done}/{len(jobs)} 項完成，需查看', 'warning'),
                      'cancelled': (f'佇列已停止：{done}/{len(jobs)} 項完成', 'stop_sign'),
                      'failed': ('佇列異常中止', 'x')}.get(record['status'], (STATUSES[record['status']], 'warning'))
        labels = (('done', '完成'), ('done_warning', '異常'), ('failed', '失敗'), ('blocked', '略過'),
                  ('cancelled', '停止'), ('pending', '未執行'))
        lines = ['｜'.join(f'{label} {counts[key]}' for key, label in labels if counts[key]) or '沒有執行任何項目',
                 '{0} – {1}｜耗時 {2}'.format(clock_text(record['started_at']), clock_text(record.get('finished_at')),
                                            elapsed_text(record.get('elapsed_seconds')))]
        problems = [job for job in jobs if job.status in ('failed', 'done_warning', 'blocked')]
        for job in problems[:5]:
            reason = error_info(job.status, job.error)[1]
            lines.append(f'• {job.path.parent.name} / {job.path.name}' + (f'：{reason}' if reason else ''))
        if len(problems) > 5:
            lines.append(f'…另有 {len(problems) - 5} 項，詳見歷史紀錄')
        if self.history_save_failed:
            lines.append('歷史紀錄儲存失敗')
        self.notifications.send('done', title, '\n'.join(lines), 3 if record['status'] == 'done' else 4, (tag,))

    def reset_bt_progress(self, total=None, enabled=None, names=None):
        for name in BT_STAGES if names is None else names:
            active = enabled is None or enabled.get(name, True)
            self.bt_progress[name] = (0, 0 if total is not None else None, total, None, active)
            self.bt_elapsed[name] = None
            self.bt_terminal[name] = None
            self.show_bt_progress(name)

    def show_bt_progress(self, name, terminal=None):
        if terminal is not None:
            self.bt_terminal[name] = terminal
        terminal = self.bt_terminal.get(name)
        percent, current, total, eta, active = self.bt_progress[name]
        self.bt_bars[name].configure(value=percent)
        if not active:
            text = "未啟用"
        else:
            remaining = eta or "估算中"
            if eta and all(part.isdigit() for part in eta.split(':')):
                remaining = elapsed_text(sum(int(part) * 60 ** index
                                             for index, part in enumerate(reversed(eta.split(':')))))
            template = "{1}/{2} 頁｜剩餘 {3}"
            complete = percent >= 100 and (current is None or total is None or current >= total)
            waiting = not percent and not current
            state = "完成" if complete else terminal
            if waiting:
                state = "未執行" if terminal in ("已停止", "失敗") else "待執行"
            if state:
                remaining = state
                template = "{1}/{2} 頁｜{3}"
            text = template.format(percent, f"{current:,}" if current is not None else "—",
                                   f"{total:,}" if total is not None else "—", remaining)
            seconds = self.bt_elapsed[name]
            if current and seconds is not None:
                # tqdm reports whole seconds; zero elapsed is an upper bound, not zero processing time.
                average = '<1.00' if seconds == 0 else '<0.01' if seconds / current < .01 else f'{seconds / current:.2f}'
                text += "｜{0} 秒／頁".format(average)
        if name == "Translation" and self.worker_rows:
            self.bt_bars[name].configure(value=0)
            text = "{0}/{1} 個 BallonsTranslator 翻譯中，各章進度見下方".format(
                sum(row["busy"] for row in self.worker_rows), len(self.worker_rows))
        self.bt_labels[name].set(text)

    def fit_columns(self, event):
        if self.app.pane_zoom.animating:
            return
        width = event.width - 4
        if width < 100 or getattr(self, "_queue_width", None) == width:
            return
        self._queue_width = width
        for column, button in enumerate(self.footer_buttons):
            button.grid(row=0, column=column, sticky="w", padx=px(2), pady=px(2))
        row = column = used = 0
        for button in self.navigation_buttons:
            size = button.winfo_reqwidth() + px(4)
            if used and used + size > width:
                row, column, used = row + 1, 0, 0
            button.grid(row=row, column=column, sticky="w", padx=px(2), pady=px(2))
            column, used = column + 1, used + size
        font = tkfont.nametofont("TkDefaultFont", root=self.root)
        name_min = min(px(180), width // 2)
        fixed = {"status": min(max(font.measure(value) for value in STATUSES.values()) + px(20), width - name_min),
                 "pages": max(px(90), font.measure("翻譯頁數") + px(16)),
                 "action": max(font.measure(value) for value in ACTIONS.values()) + px(20),
                 "error_reason": px(180)}
        visible = ["status"]
        for column in ("pages", "action", "error_reason"):
            if name_min + sum(fixed[key] for key in (*visible, column)) <= width:
                visible.append(column)
        self.tree.configure(displaycolumns=visible)
        for column, size in fixed.items():
            self.tree.column(column, width=size, minwidth=size, stretch=False)
        self.tree.column("#0", width=width - sum(fixed[key] for key in visible),
                         minwidth=name_min, stretch=False)


    def update_selection_details(self):
        """Selected rows in plain words: what they are, how far along, and how many pages."""
        selection = self.tree.selection()
        if not selection:
            self.selection_details.set("")
            return
        selected = self.selected_job_ids()
        jobs = [job for job in self.jobs if str(id(job)) in selected]
        item = selection[0]
        job = next((job for job in jobs if len(selection) == 1 and str(id(job)) == item), None)
        if job:
            pages = " · {0}".format(self.selection_page_count([job])) if job.action == "translate" else ""
            lines = (f"{job.path.name} · {STATUSES[job.status]}", f"動作：{ACTIONS[job.action]}{pages}",
                     error_summary(job.status, job.error), str(job.path))
        else:
            paths = {job.path for job in jobs}
            series = len({path.parent for path in paths})
            merged = sum(folder_kind(path.name) == "merged" for path in paths)
            heading = Path(item.split(":", 1)[1]).name if len(selection) == 1 else f"已選取 {len(jobs)} 項"
            scope = "".join((f"共 {len(jobs)} 項", f"，{series} 部漫畫" if series > 1 else "",
                             f"，含 {merged} 個整合章節" if merged else ""))
            states = Counter(STATUSES[job.status] for job in jobs)
            progress = scope + "：" + " · ".join(f"{name} {count}" for name, count in states.most_common())
            translations = [job for job in jobs if job.action == "translate"]
            pages = "頁數：{0}（待執行 {1}）".format(
                self.selection_page_count(translations),
                self.selection_page_count([job for job in translations if job.status in READY])) if translations else ""
            lines = (heading, progress, pages, item.split(":", 1)[1] if len(selection) == 1 else "")
        self.selection_details.set("\n".join(filter(None, lines)))

    def selection_page_count(self, jobs):
        keys = [j.path for j in jobs if j.action == "translate"]
        counts = [self.count_cache.get(key) for key in keys]
        text = "{0} 頁".format(f"{sum(count for count in counts if count is not None):,}")
        if counts and all(count is None for count in counts):
            text = "尚未確認"
        calculating = sum(key not in self.count_cache for key in keys)
        unknown = counts.count(None) - calculating
        if calculating:
            text += "（{0} 項計數中）".format(calculating)
        if unknown:
            text += "（{0} 項無法計數）".format(unknown)
        return text

    def workflow_mode(self):
        return next((key for key, label in WORKFLOWS.items() if label == self.workflow.get()), "parallel")

    def workflow_changed(self):
        self.update_controls()
        self.app.save_settings()

    def update_controls(self):
        self.update_selection_details()
        busy = self.running or self.app.manga_busy
        for control in self.controls:
            control.configure(state="disabled" if busy else "normal")
        for button in self.account_buttons if self.account_busy else ():
            button.configure(state="disabled")
        self.sync_steps(busy)
        self.app.sync_library_controls(busy)
        resumable = self.running and self.pause_requested.is_set() and not self.stop.is_set()
        self.workflow_choice.configure(state="disabled" if busy else "normal")
        targets = () if busy else self.start_targets()
        start_text = START_TEXT[self.workflow_mode()]
        if resumable:
            start_text = "繼續佇列"
        elif targets and self.tree.selection():
            start_text = "執行選取（{0} 項）".format(len(targets))  # A selection limits the run to it.
        self.start_button.configure(text=start_text, state="normal" if resumable or targets else "disabled")
        self.stop_button.configure(state="normal" if self.running and not self.stop.is_set() else "disabled",
                                   text="立即停止" if self.pause_requested.is_set() else "停止")
        selection = self.tree.selection()
        selected = self.selected_job_ids()
        enabled = {
            "移除選取": bool(selected),
            "重試": bool(self.retry_targets()),
            "重新翻譯": bool(self.retranslate_targets()),
            "強制重新匯出": bool(self.force_export_targets()),
            "清除已完成": any(j.status in ("done", "done_warning") for j in self.jobs),
        }
        for label, direction in (("上移", -1), ("下移", 1)):
            enabled[label] = any(str(id(job)) in selected and 0 <= index + direction < len(self.jobs)
                                 and str(id(self.jobs[index + direction])) not in selected
                                 for index, job in enumerate(self.jobs))
        enabled["移到最上"], enabled["移到最下"] = enabled["上移"], enabled["下移"]
        self.action_states = {label: "normal" if not busy and value else "disabled" for label, value in enabled.items()}
        # Deselecting is harmless while the queue runs.
        self.action_states["取消選取"] = "normal" if selection else "disabled"

    def filter_jobs(self):
        self.search_after = restart_after(self.root, self.search_after, SEARCH_DELAY, self.apply_queue_filter)

    def apply_queue_filter(self):
        self.render()
        self.update_controls()

    def render(self, refresh_counts=False):
        if self.search_after is not None:
            self.root.after_cancel(self.search_after)
            self.search_after = None
        if refresh_counts:
            self.count_cache.clear()
            self.count_generation += 1
        view = self.tree.yview()
        focus = self.tree.focus()
        selected = set(self.tree.selection())
        open_groups = {}
        for root in self.tree.get_children():
            for item in (root, *self.tree.get_children(root)):
                open_groups[item] = self.tree.item(item, "open")
        self.tree.delete(*self.tree.get_children())
        self.pending_file_counts = {}
        keys = {j.path for j in self.jobs}
        self.count_cache = {key: value for key, value in self.count_cache.items() if key in keys}
        single_root = len({job.path.parent.parent for job in self.jobs}) == 1
        query = self.search.get().strip().replace("\\", "/").casefold()
        visible = 0
        for index, job in enumerate(self.jobs, 1):
            item = str(id(job))
            if job.action == "translate" and job.status in READY:
                self.pending_file_counts[item] = self.count_cache.get(job.path)
            if query and query not in str(job.path).replace("\\", "/").casefold():
                continue
            visible += 1
            root = "path:" + str(job.path.parent.parent)
            series = "series:" + str(job.path.parent)
            if not self.tree.exists(root):
                path = job.path.parent.parent
                self.tree.insert("", "end", iid=root, text=(path.name or str(path)) if single_root else str(path),
                                 open=bool(query) or open_groups.get(root, single_root))
            if not self.tree.exists(series):
                self.tree.insert(root, "end", iid=series, text=job.path.parent.name, open=bool(query) or open_groups.get(series, False))
            self.tree.insert(series, "end", iid=item, text=f"{index}. {job.path.name}", tags=(job.status,),
                             values=(FOLDER_KINDS[folder_kind(job.path.name)], ACTIONS[job.action], "" if job.action == "translate" else "—", STATUSES[job.status],
                                     error_summary(job.status, job.error)))
        # One call: each selection change queues a <<TreeviewSelect>> that reruns update_controls.
        restored = [item for item in selected if self.tree.exists(item)]
        if restored:
            self.tree.selection_set(restored)
        if focus and self.tree.exists(focus):
            self.tree.focus(focus)
        if view:
            self.tree.yview_moveto(view[0])
        self.search_count.set("顯示 {0} / {1} 項".format(visible, len(self.jobs)))
        self.update_group_counts()
        self.update_summary()
        self.count_pages()

    def count_pages(self):
        if self.counting:
            return
        keys = {j.path for j in self.jobs if j.action == "translate"}
        missing = keys.difference(self.count_cache)
        if not missing:
            return
        self.counting = True
        generation = self.count_generation
        totals = {path: count for path, count in getattr(self.app, 'chapter_page_counts', {}).items() if path not in self.recount}
        self.recount.difference_update(missing)
        def work():
            results = {}
            for path in missing:
                try:
                    count = totals[path] if path in totals else image_count(path)
                    results[path] = count or None  # A chapter without pages cannot be translated.
                except (OSError, ValueError, TypeError):
                    results[path] = None
            self.count_results.put((generation, results))
        threading.Thread(target=work, daemon=True).start()
        self.count_after = self.root.after(50, self.poll_counts)

    def close_counts(self, event):
        if event.widget is self.root and self.search_after is not None:
            self.root.after_cancel(self.search_after)
            self.search_after = None
        if event.widget is self.root and self.count_after is not None:
            self.root.after_cancel(self.count_after)
            self.count_after = None

    def poll_counts(self):
        self.count_after = None
        try:
            generation, results = self.count_results.get_nowait()
        except queue.Empty:
            self.count_after = self.root.after(50, self.poll_counts)
            return
        self.counting = False
        if generation == self.count_generation:
            self.count_cache.update(results)
        self.pending_file_counts = {str(id(j)): self.count_cache.get(j.path)
                                    for j in self.jobs if j.action == "translate" and j.status in READY}
        self.update_group_counts()
        self.update_summary()
        self.update_selection_details()
        self.count_pages()

    def update_group_counts(self):
        groups = {}
        for job in self.jobs:
            item = str(id(job))
            if not self.tree.exists(item):
                continue
            key = job.path
            count = self.count_cache.get(key)
            if job.action == "translate":
                pages = "{0} 頁".format(f"{count:,}") if count is not None else "計數中" if key not in self.count_cache else "無法計數"
                self.tree.set(item, "pages", pages)
            for group in ("path:" + str(job.path.parent.parent), "series:" + str(job.path.parent)):
                paths, keys = groups.setdefault(group, (set(), set()))
                paths.add(job.path)
                if job.action == "translate":
                    keys.add(key)
        for group, (paths, keys) in groups.items():
            merged = sum(folder_kind(path.name) == "merged" for path in paths)
            self.tree.set(group, "kind", "{0} 單一｜{1} 整合".format(len(paths) - merged, merged))
            counts = [self.count_cache.get(key) for key in keys]
            text = "{0} 頁".format(f"{sum(count for count in counts if count is not None):,}") if keys else "—"
            calculating = sum(key not in self.count_cache for key in keys)
            unknown = counts.count(None) - calculating
            if calculating:
                text += "（{0} 項計數中）".format(calculating)
            if unknown:
                text += "（{0} 項無法計數）".format(unknown)
            self.tree.set(group, "pages", text)

    def update_summary(self):
        counts = [self.pending_file_counts.get(str(id(job))) for job in self.jobs
                  if job.action == "translate" and job.status in READY]
        total_pages = sum(count for count in counts if count is not None)
        files = "｜待翻譯 {0} 頁".format(f"{total_pages:,}")
        if counts and all(count is None for count in counts):
            files = "｜" + "頁數尚未確認"
        notes = ""
        unknown = counts.count(None)
        calculating = sum(j.path not in self.count_cache for j in self.jobs
                          if j.action == "translate" and j.status in READY)
        if calculating:
            notes += "（{0} 項計數中）".format(calculating)
        if unknown > calculating:
            notes += "（{0} 項無法計數）".format(unknown - calculating)
        failures = sum(j.status == "failed" for j in self.jobs)
        retries = "｜失敗 {0}".format(failures) if failures else ""
        pending = sum(j.status in READY for j in self.jobs)
        done = sum(j.status in ("done", "done_warning") for j in self.jobs)
        attention = sum(j.status in ("failed", "cancelled", "blocked") for j in self.jobs)
        self.summary.set("佇列 {0} 項｜待執行 {1}｜完成 {2}｜需處理 {3}".format(
            len(self.jobs), pending, done, attention) + retries + files + notes)
        preview = "佇列 {0} 項 · 待執行 {1} · 完成 {2}".format(len(self.jobs), pending, done)
        if attention:
            preview += " · 需處理 {0}".format(attention)
        if failures:
            preview += " · 失敗 {0}".format(failures)
        if counts:
            pages = files.lstrip("｜ |") if any(count is not None for count in counts) else "頁數尚未確認"
            preview += "\n" + pages + notes
        self.summary_preview.set(preview)

    def browse(self, variable, directory):
        selected = filedialog.askdirectory(initialdir=variable.get() or None) if directory else filedialog.askopenfilename()
        if selected:
            variable.set(selected)
            if variable is self.installation:
                self.config.set(str(Path(selected) / "config" / "config.json"))
                self.python.set("")
            self.app.save_settings()

    def command(self, chapter=None):
        return translator_command(self.installation.get(), self.config.get(), self.python.get(), chapter)

    def open_settings(self):
        if self.app.manga_busy or (self.editor and self.editor.poll() is None):
            return
        try:
            command, root, env = self.command()
            self.editor = subprocess.Popen(command, cwd=root, env=env,
                                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            self.app.save_settings()
        except (OSError, ValueError) as error:
            logger.exception("translator_settings_failed")
            messagebox.showerror("BallonsTranslator", str(error))

    def open_logs(self):
        try:
            log_path().parent.mkdir(parents=True, exist_ok=True)
            os.startfile(log_path().parent)
        except OSError as error:
            messagebox.showerror("開啟紀錄資料夾", str(error))

    def add_paths(self, paths, action=None, picked=()):
        if self.running or self.app.manga_busy:
            return
        if action is not None and action not in ACTIONS:
            raise ValueError(action)
        affected = []
        picked = {Path(path).resolve() for path in picked}
        for path in paths:
            path = Path(path).resolve()
            job_action = action_for(path, self.app.komga_path.get(), path in picked) if action is None else action
            self.count_generation += 1
            self.count_cache = {key: value for key, value in self.count_cache.items() if key != path}
            existing = next((job for job in self.jobs if job.path == path and job.action == job_action), None)
            if existing:
                self.recount.add(path)
                existing.status, existing.error = "pending", ""
            else:
                existing = Job(path, job_action)
                self.jobs.append(existing)
            affected.append(str(id(existing)))
        self.render()
        self.app.show_tab(self.queue_tab)
        visible = next((item for item in affected if self.tree.exists(item)), None)
        if visible:
            self.tree.see(visible)
        if affected:
            self.label.set("已加入 {0} 項".format(len(set(affected))))
        self.update_controls()
        self.app.save_settings()

    def add_selected(self):
        if not self.app.source_is_current():
            return
        paths = self.app.selected_chapters()
        if not paths:
            messagebox.showinfo("主佇列", "請先選擇父系列或章節")
            return
        self.add_paths(paths, picked=self.app.selected_chapters(series=False))

    def add_directory(self):
        path = filedialog.askdirectory()
        if path:
            self.add_paths([path], picked=[path])

    def show_context_menu(self, event):
        if self.search_after is not None:
            self.apply_queue_filter()
        if self.tree.identify_region(event.x, event.y) not in ("tree", "cell"):
            return
        item = self.tree.identify_row(event.y)
        if not item:
            return
        if item not in self.tree.selection():
            self.tree.selection_set(item)
        self.tree.focus(item)
        self.update_controls()
        self.sync_menu(self.context_menu)
        try:
            self.context_menu.tk_popup(event.x_root, event.y_root)
        finally:
            self.context_menu.grab_release()
        return "break"

    def selected_job_ids(self):
        if self.search_after is not None:
            self.apply_queue_filter()
        selected = set()
        def collect(item):
            children = self.tree.get_children(item)
            if children:
                for child in children:
                    collect(child)
            else:
                selected.add(item)
        for item in self.tree.selection():
            collect(item)
        return selected

    def selected_paths(self):
        selected = self.selected_job_ids()
        return [job.path for job in self.jobs if str(id(job)) in selected]

    def remove(self, confirm=False):
        if self.running or self.app.manga_busy:
            return
        selected = self.selected_job_ids()
        if not selected:
            return
        if confirm and not messagebox.askyesno(
                "移除佇列項目",
                "確定移除選取的 {0} 個佇列項目？\n漫畫資料夾與檔案會保留。".format(len(selected)),
                parent=self.root, default=messagebox.NO):
            return
        self.jobs[:] = [job for job in self.jobs if str(id(job)) not in selected]
        self.changed()

    def clear_completed(self):
        if not self.running and not self.app.manga_busy:
            self.jobs[:] = [job for job in self.jobs if job.status not in ("done", "done_warning")]
            self.changed()

    def retry_targets(self):
        selected = self.selected_job_ids()
        selection = self.tree.selection()
        return [job for job in self.jobs
                if (not selection and job.status in ("failed", "done_warning"))
                or (str(id(job)) in selected and
                    (job.status in ("failed", "done_warning", "cancelled", "blocked")
                     or (job.status == "done" and selection == (str(id(job)),))))]

    def retranslate_targets(self):
        """Selected jobs in any idle state (export jobs included), else failed translations."""
        if not self.tree.selection():
            return [job for job in self.retry_targets() if job.action == "translate"]
        selected = self.selected_job_ids()
        return [job for job in self.jobs if str(id(job)) in selected and job.status != "running"]

    def retranslate(self):
        """Translate again, turning export jobs into translations, even when the chapter was translated cleanly."""
        if self.running or self.app.manga_busy:
            return
        targets = self.retranslate_targets()
        if not targets:
            return
        for job in targets:
            invalidate_translated(job.path)
            job.action = "translate"
        # A path that now has two translate jobs keeps only the first one.
        seen, kept = set(), []
        for job in self.jobs:
            key = (job.path, job.action)
            if key not in seen:
                seen.add(key)
                kept.append(job)
        self.jobs[:] = kept
        self.render()
        paths = {job.path for job in targets}
        self.retry([job for job in kept if job.path in paths and job.action == "translate"])

    def force_export_targets(self):
        return [job for job in self.retry_targets() if job.should_export(self.export.get())]

    def force_export(self):
        """Retry, rebuilding the CBZ even when the source is unchanged."""
        targets = self.force_export_targets()
        output = self.app.komga_path.get().strip()
        if not targets or not output:
            return self.retry()
        state_file = Path(output) / ".comic-sorting-state.json"
        try:
            state = load_json(state_file, {}, strict=True)
            for job in targets:
                record = state.get(f"{job.path.parent.name}/{job.path.name}")
                if isinstance(record, dict):
                    # Cleared result images are verified by originalFingerprint, which stays.
                    record.pop("fingerprint", None)
            save_json(state_file, state)
        except (OSError, ValueError) as error:
            messagebox.showerror("強制重新匯出", f"{state_file}\n{error}")
            return
        self.retry()

    @staticmethod
    def reset_status(job):
        """Back to pending, or prepared when its preprocessing is still valid."""
        job.status, job.error = "pending", ""
        if job.action == "translate" and (job.path / MARKER).is_file():
            try:
                if prepared(job.path, image_files(job.path)):
                    job.status = "prepared"
            except (OSError, ValueError):
                pass  # Missing sources remain pending for normal validation.

    def retry(self, targets=None):
        if self.running or self.app.manga_busy:
            return
        targets = self.retry_targets() if targets is None else targets
        if not targets:
            return
        items = [str(id(job)) for job in targets]
        if any(not self.tree.exists(item) for item in items):
            self.search.set("")
            self.apply_queue_filter()
        self.count_generation += 1
        paths = {job.path for job in targets}
        self.count_cache = {key: value for key, value in self.count_cache.items() if key not in paths}
        for job in targets:
            self.reset_status(job)
            self.recount.add(job.path)
        self.tree.selection_set(items)
        for item in items:
            parent = self.tree.parent(item)
            while parent:
                self.tree.item(parent, open=True)
                parent = self.tree.parent(parent)
        self.tree.focus(items[0])
        self.tree.see(items[0])
        self.changed()

    def move(self, direction, *, to_edge=False):
        if self.running or self.app.manga_busy:
            return
        selected = self.selected_job_ids()
        if to_edge:
            moving = [job for job in self.jobs if str(id(job)) in selected]
            remaining = [job for job in self.jobs if str(id(job)) not in selected]
            self.jobs[:] = moving + remaining if direction < 0 else remaining + moving
            self.changed()
            selection = self.tree.selection()
            if selection:
                self.tree.see(selection[0] if direction < 0 else selection[-1])
            return
        indices = range(len(self.jobs)) if direction < 0 else range(len(self.jobs) - 1, -1, -1)
        for index in indices:
            target = index + direction
            if (str(id(self.jobs[index])) in selected and 0 <= target < len(self.jobs)
                    and str(id(self.jobs[target])) not in selected):
                self.jobs[index], self.jobs[target] = self.jobs[target], self.jobs[index]
        self.changed()

    def changed(self):
        self.render()
        self.update_controls()
        self.app.save_settings()

    def show_details(self, _event=None):
        selected = set(self.tree.selection())
        for job in self.jobs:
            if str(id(job)) in selected:
                status = "前處理完成／待翻譯" if job.status == "prepared" else STATUSES[job.status]
                messagebox.showinfo("工作詳情", f"{job.path}\n{ACTIONS[job.action]} / {status}\n\n{error_summary(job.status, job.error)}")
                break

    def confirm_cleanup(self):
        if self.workflow_mode() == "prepare":
            return True
        needs_cleanup = (self.cleanup.get() or self.remove_series.get()
                         or any(j.action == "cleanup" for j in self.active_jobs))
        return not needs_cleanup or messagebox.askyesno(
            "確認清理", "只清理已完整匯出且 CBZ 驗證通過的 mask / inpainted。\n未匯出、檔案已變更或驗證失敗的章節會保留。\n清理無法復原，確定繼續？"
            + self.extra_cleanup_text())

    def extra_cleanup_text(self):
        return "".join("\n\n" + text for text, enabled in (
            ("也會清除 result（已翻譯圖片），只保留 CBZ。", self.cleanup_result.get()),
            ("作品內所有章節都匯出驗證後，整個作品資料夾會移至資源回收筒。", self.remove_series.get())) if enabled)

    def validate(self, translate=False, jobs=None):
        pending = [job for job in (self.jobs if jobs is None else jobs) if job.status in READY]
        error_tab = self.queue_tab
        try:
            translating = translate or any(job.action == "translate" for job in pending)
            if translating:
                error_tab = self.settings_tab
                if self.editor and self.editor.poll() is None:
                    raise ValueError("請先在 BallonsTranslator 儲存設定並關閉原生介面")
                self.command()
                error_tab = self.queue_tab
            preparing = self.workflow_mode() == "prepare"
            exporting = not preparing and ((translate and self.export.get())
                                           or any(job.should_export(self.export.get()) for job in pending))
            cleaning = not preparing and ((translating and self.cleanup.get())
                                          or any(job.action == "cleanup" for job in pending))
            if cleaning and translating and self.cleanup.get() and not self.export.get():
                raise ValueError("請先勾選匯出 CBZ，再啟用清理")
            if (exporting or cleaning) and not self.app.komga_path.get().strip():
                error_tab = self.settings_tab
                raise ValueError("請設定 Komga 輸出路徑")
            if exporting:
                error_tab = self.settings_tab
                self.app.gcs_upload.queue_config()  # Reject a bad bucket before translating.
                error_tab = self.queue_tab
            return True
        except (OSError, ValueError) as error:
            logger.exception("queue_validation_failed")
            messagebox.showerror("佇列設定", str(error))
            self.app.show_tab(error_tab)
            return False

    def press_stop(self):
        if self.pause_requested.is_set():
            self.request_stop()
        else:
            self.request_pause()

    def request_pause(self):
        if self.running and not self.stop.is_set():
            self.pause_requested.set()
            self.label.set("完成目前章節後暫停；再按「立即停止」會中斷目前章節")
            self.update_controls()

    def request_stop(self):
        self.stop.set()
        if self.running:
            self.label.set("佇列停止中")
        self.update_controls()

    def clear_selection(self):
        self.tree.selection_remove(self.tree.selection())
        self.update_controls()

    def start_targets(self):
        selected = self.selected_job_ids()
        has_selection = bool(self.tree.selection())
        # Single-phase workflows only preprocess or translate; export and cleanup wait for a full run.
        single_phase = self.workflow_mode() != "parallel"
        return tuple(job for job in self.jobs if job.status in READY
                     and (not has_selection or str(id(job)) in selected)
                     and (not single_phase or job.action == "translate"))

    def configure_start(self, jobs):
        if not self.tree.selection():
            return jobs
        translations = [job for job in jobs if job.action == "translate"]
        series = list(dict.fromkeys(job.path.parent for job in translations))
        if len(series) > 1:
            order = QueueStartDialog(self.root, series, reorder=True).result
            if order is None:
                return ()
            if order != series:
                ranks = {path: index for index, path in enumerate(order)}
                return tuple(sorted(jobs, key=lambda job: ranks.get(job.path.parent, len(ranks))))
        elif len(series) == 1 and any(item.startswith(("series:", "path:")) for item in self.tree.selection()):
            singles = list(dict.fromkeys(job.path for job in translations if folder_kind(job.path.name) != "merged"))
            if len(singles) > 1:
                chosen = QueueStartDialog(self.root, singles).result
                if chosen is None:
                    return ()
                excluded = set(singles).difference(chosen)
                return tuple(job for job in jobs if job.path not in excluded)
        return jobs

    def start(self, cleanup_confirmed=False, *, scheduled_jobs=None, configure=False):
        if self.running and self.pause_requested.is_set() and not self.stop.is_set():
            self.pause_requested.clear()
            self.label.set("佇列繼續處理")
            self.update_controls()
            return
        if self.running or self.app.manga_busy:
            return
        if self.history_save_failed and not self.save_history(refresh=False):
            return
        self.render()
        self.active_jobs = self.start_targets() if scheduled_jobs is None else tuple(scheduled_jobs)
        if configure:
            self.active_jobs = self.configure_start(self.active_jobs)
        if not self.active_jobs or not self.validate(jobs=self.active_jobs):
            return
        if not cleanup_confirmed and not self.confirm_cleanup():
            return
        if not self.app.save_settings():
            return
        self.phase_jobs.clear()
        self.bt_job_indices.clear()
        self.update_summary()
        self.stage_times.clear()
        self.notified_jobs.clear()
        self.history_run = dict(id=uuid.uuid4().hex, started_at=datetime.now().astimezone().isoformat(timespec='seconds'),
                                finished_at=None, elapsed_seconds=None, status='running',
                                jobs=[dict(path=str(job.path), action=job.action) for job in self.active_jobs])
        if not self.save_history():
            self.history_run = None
            self.history_save_failed = False
            return
        self.running = True
        self.started_at = time.monotonic()
        self.elapsed_label.set('00:00:00')
        for label in self.time_labels.values():
            label.set("累計 —")
        self.stop.clear()
        self.failure = None
        self.pause_requested.clear()
        self.paused_at = None
        self.app.set_manga_busy(True)
        self.app.show_tab(self.queue_tab)
        self.total.configure(maximum=len(self.active_jobs), value=0)
        self.stage.configure(value=0)
        self.stage.pack_forget()
        self.reset_bt_progress()
        previous_failures, blocked_jobs = set(), set()
        indices = {id(job): index for index, job in enumerate(self.active_jobs)}
        for job in self.jobs:
            if job.status in ("failed", "cancelled", "blocked"):
                previous_failures.add(job.path)
            elif id(job) in indices and job.path in previous_failures:
                blocked_jobs.add(indices[id(job)])
        self.run_account = self.active_account = codex_accounts.pick(
            list(self.accounts), self.active_account, self.account_limits, datetime.now(), self.usable_account)
        self.render_accounts()
        self.show_worker_rows(self.translate_worker_count() if self.workflow_mode() in ("parallel", "translate") else 1)
        options = (dict(self.settings(), export_webp=self.app.export_webp.get(), manga_root=self.app.base_path.get(),
                        gcs_upload=self.app.gcs_upload.queue_config(), bt_account_dir=self.run_account),
                   self.app.komga_path.get(), True)
        threading.Thread(target=run_queue, args=(self.active_jobs, *options, self.stop, self.events.put),
                         kwargs={'pause': self.pause_requested, 'checkpoint': self.checkpoint, 'blocked_jobs': blocked_jobs}, daemon=True).start()
        self.root.after(50, self.poll)

    def checkpoint(self):
        ready = threading.Event()
        self.events.put(("checkpoint", ready))
        while not ready.wait(.1):
            if self.stop.is_set():
                return False
        return not self.stop.is_set()

    def apply_status(self, index, status, error, phase, names):
        """Record a job's new status and refresh its row, progress bars and the queue label."""
        job = self.active_jobs[index]
        job.status, job.error = status, error
        visible = self.tree.exists(str(id(job)))
        if visible:
            self.tree.set(str(id(job)), "status", (("前處理中" if phase == "prepare" else "翻譯中")
                if phase and job.status == "running" else STATUSES[job.status]))
        code, reason = error_info(job.status, job.error)
        if code:
            logger.warning("queue_status path=%s error_code=%s reason=%s", job.path, code, reason)
        if visible:
            self.tree.set(str(id(job)), "error_reason", reason)
        if job.status == "running":
            if visible:
                self.tree.see(str(id(job)))
            self.stage.configure(value=0)
            self.stage.pack_forget()
            self.reset_bt_progress(names=names)
            self.bt_job_indices.update(dict.fromkeys(names, index))
            if phase is None:
                self.label.set("佇列停止中" if self.stop.is_set() else "正在處理：{0}".format(job.path.name))
        elif job.status in ("failed", "cancelled"):
            for name in names:
                if self.bt_job_indices.get(name) == index:
                    self.show_bt_progress(name, STATUSES[job.status])
        if phase == 'translate' and job.status != "running" and self.phase_jobs.get('step'):
            self.phase_jobs['step'] = ''  # Its export/upload ended with the job.
            self.show_phase_label()
        if phase and any(self.bt_job_indices.get(name) == index for name in names):
            self.phase_jobs[phase] = job.path.name if job.status == "running" else '—'
            self.show_phase_label()

    def show_phase_label(self):
        step = self.phase_jobs.get('step')
        self.label.set("佇列停止中" if self.stop.is_set() else "前處理：{0}｜翻譯：{1}{2}".format(
            self.phase_jobs.get('prepare', '—'), self.phase_jobs.get('translate', '—'), f"（{step}）" if step else ""))

    def poll(self):
        try:
            self.process_events()
        except Exception:
            # Keep draining: the workers stop and their 'done' event still finishes the run and frees the library.
            self.stop.set()
            self.root.after(50, self.poll)
            raise

    def process_events(self):
        if self.running and self.started_at is not None:
            now = time.monotonic() if self.paused_at is None else self.paused_at
            self.elapsed_label.set(elapsed_text(now - self.started_at))
        changed = False
        controls_changed = False
        summary_changed = False
        for _ in range(100):
            try:
                event = self.events.get_nowait()
            except queue.Empty:
                break
            phase = None
            names = tuple(BT_STAGES)
            slot = None
            if event[0] == "phase_event":
                _, phase, event, *tag = event
                slot = tag[0] if tag and tag[0] < len(self.worker_rows) else None
                names = tuple(name for name in BT_STAGES if (name == "Translation") == (phase == "translate"))
                if event[0] in ("bt_progress",) and event[1] not in names:
                    continue
                if event[0] == "stage_time" and event[2] not in names:
                    continue
                if slot is not None and event[0] in ("bt_reset", "bt_progress"):
                    self.update_worker(slot, event)
                    continue
            if event[0] == "checkpoint":
                try:
                    if not self.app.save_settings() or not self.save_history():
                        self.stop.set()
                    changed = False
                except Exception:
                    self.stop.set()
                    raise
                finally:
                    event[1].set()
            elif event[0] == "status":
                self.apply_status(event[1], event[2], event[3], phase, names)
                if slot is not None:
                    self.update_worker(slot, event)
                changed = summary_changed = controls_changed = True
            elif event[0] == "phase_failed":
                self.failure = event[2]
                summary_changed = controls_changed = True
            elif event[0] == "paused":
                self.show_paused(event[1])
                controls_changed = True
            elif event[0] == "resumed":
                self.show_resumed(event[1])
                controls_changed = True
            elif event[0] == "stage_time":
                _, index, name, seconds = event
                self.stage_times[index, name] = max(seconds, self.stage_times.get((index, name), 0))
                total = sum(value for (_, stage), value in self.stage_times.items() if stage == name)
                self.time_labels[name].set("累計 {0}".format(elapsed_text(total)))
                self.bt_elapsed[name] = seconds
                self.show_bt_progress(name)
            elif event[0] == "job_time" and self.history_run is not None:
                self.history_run['jobs'][event[1]].update(started_at=event[2], finished_at=event[3], elapsed_seconds=event[4])
                self.notify_job(event[1])
            elif event[0] == "run_time":
                if self.history_run is not None:
                    self.history_run.update(started_at=event[1], finished_at=event[2], elapsed_seconds=event[3])
                self.started_at = None
                self.elapsed_label.set(elapsed_text(event[3]))
            elif event[0] == "bt_reset":
                self.reset_bt_progress(event[1], event[2], names=names)
            elif event[0] == "bt_progress":
                name, percent, current, total, eta = event[1:]
                self.bt_progress[name] = (percent, current, total, eta, True)
                self.bt_elapsed[name] = None  # Only pair page counts with timing from the same progress report.
                self.show_bt_progress(name)
            elif event[0] == "stage":
                chapter = event[3] + " " if len(event) > 3 and event[3] else ""
                if phase is not None:
                    # Export and upload may overlap the next translation; name the chapter they belong to.
                    self.phase_jobs['step'] = ('' if event[2] >= 100 else f"{chapter}上傳 GCS" if event[1] == "上傳"
                                               else f"{chapter}{event[1]} {event[2]}%")
                    self.show_phase_label()
                    continue
                if not self.stop.is_set():
                    self.label.set(f"{chapter}{event[1]}: {event[2]}%")
                self.stage.pack(fill="x", after=self.total)
                self.stage.configure(value=event[2])
            elif event[0] == "total":
                self.total.configure(value=event[1])
                if self.history_run is not None:
                    self.history_run['elapsed_seconds'] = time.monotonic() - self.started_at
                    self.save_history()
            elif event[0] == "result":
                if self.open_after_completion.get():
                    self.open_result(event[1])
            elif event[0] == "done":
                if summary_changed:
                    self.update_summary()
                self.finish_run()
                return
        if summary_changed:
            self.update_summary()
        if controls_changed:
            self.update_controls()
        if changed and not self.app.save_settings():
            self.stop.set()
        self.root.after(50, self.poll)

    def show_paused(self, paused_at):
        self.paused_at = paused_at
        elapsed = self.paused_at - self.started_at
        self.elapsed_label.set(elapsed_text(elapsed))
        self.label.set("佇列停止中" if self.stop.is_set() else "已暫停；按「繼續佇列」恢復")
        for name in BT_STAGES:
            if self.bt_terminal.get(name) is None:
                self.show_bt_progress(name, "已暫停")
        if self.history_run is not None:
            self.history_run['elapsed_seconds'] = elapsed
            self.save_history()

    def show_resumed(self, paused_seconds):
        self.started_at += paused_seconds
        self.paused_at = None
        for name in BT_STAGES:
            if self.bt_terminal.get(name) == "已暫停":
                self.bt_terminal[name] = None
                self.show_bt_progress(name)
        if not self.stop.is_set():
            self.label.set("佇列繼續處理")

    def open_result(self, path):
        try:
            if path.is_dir():
                os.startfile(path)
            elif path.is_file():
                subprocess.Popen(f'explorer.exe /select,"{path}"')
            else:
                raise FileNotFoundError("檔案已不存在")
            logger.info("translation_result_opened path=%s", path)
        except OSError as error:
            logger.exception("translation_result_open_failed path=%s", path)
            messagebox.showwarning("無法開啟結果位置", f"{path}\n\n{error}")

    def finish_run(self):
        """Record the outcome, release the library and refresh only the series this run touched."""
        outcome, message = run_outcome([job.status for job in self.active_jobs], self.stop.is_set(), self.failure)
        try:
            if self.history_run is not None:
                self.history_run['status'] = outcome
                self.save_history()
                self.notify_run()
            if outcome == 'cancelled':
                # A manual stop interrupts work, it does not fail it: the next start picks these up again.
                for job in self.active_jobs:
                    if job.status == 'cancelled':
                        self.reset_status(job)
                self.render()
        finally:
            # A failed record or notice must not leave the queue running and the library locked.
            self.running = False
            self.pause_requested.clear()
            self.paused_at = None
            self.app.set_manga_busy(False)
        codes = [(job, error_info(job.status, job.error)[0]) for job in self.active_jobs if job.status == "failed"]
        quota = [job for job, code in codes if code == "LLM_QUOTA"]
        auth = [job for job, code in codes if code == "LLM_AUTH"]
        hours = self.resume_hours()
        switched = False
        if quota or auth:
            # This account waits (or needs signing in again); the next usable one continues right away.
            self.account_limits[self.run_account] = (codex_accounts.RELOGIN if auth else (
                datetime.now() + timedelta(hours=hours or 5)).isoformat(timespec="minutes"))
            self.active_account = codex_accounts.pick(list(self.accounts), self.run_account, self.account_limits,
                                                      datetime.now(), self.usable_account)
            switched = self.active_account != self.run_account
            self.render_accounts()
            # The failure stays in history; the chapters themselves were never wrong, so they run again.
            for job in auth + (quota if switched or hours else []):
                self.reset_status(job)
            self.render()
            reason = "「{0}」登入失效".format(self.accounts[self.run_account]) if auth else "額度用完"
            message = reason + ("，請重新登入後再開始" if auth else "，佇列已停止")
        if switched or (quota and not auth and hours):
            due = self.scheduler.add_resume([job for job in self.active_jobs if job.status in READY],
                                            0 if switched else hours)
            message = (reason + "，已換成「{0}」並立即續跑".format(self.accounts[self.active_account]) if switched
                       else "額度用完，已排程 {0} 自動續跑".format(due.strftime("%m-%d %H:%M")))
            logger.info("queue_account_resume_scheduled auth=%s hours=%s switched=%s due=%s", bool(auth), hours,
                        switched, due.isoformat(timespec="minutes"))
        self.label.set(message)
        self.app.save_settings()
        if self.app.base_path.get():
            self.app.refresh_series({job.path.parent for job in self.active_jobs})
