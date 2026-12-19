"""The Codex accounts tab of the translation queue: list, sign in, choose and remove accounts."""
from datetime import datetime
from pathlib import Path
import threading
import tkinter as tk
from tkinter import messagebox, ttk
import webbrowser

from app_logging import logger, redact
from ui_interactions import wrap_to_width
from ui_theme import px
import codex_accounts


class CodexAccountsPanel:
    """Mixed into TranslationQueue, which owns the accounts, their limits and the BT paths."""

    def build_accounts_panel(self):
        # A tab of its own: the settings tab has no room left and does not scroll.
        tab = self.accounts_tab = ttk.Frame(self.app.work_tabs)
        self.app.work_tabs.add(tab, text="Codex 帳號")
        box = ttk.LabelFrame(tab, text="Codex 帳號", padding=px(8))
        box.pack(fill="x", padx=px(8), pady=px(8))
        wrap_to_width(ttk.Label(box, wraplength=px(560), justify="left", style="Muted.TLabel",
                                text="額度用完時，自動換下一個可用帳號並立即續跑；用完的帳號等下方時數"
                                     "（設 0 時為 5 小時）後才再使用。")).pack(fill="x")
        resume = ttk.Frame(box)
        resume.pack(fill="x", pady=px(6, 0))
        ttk.Label(resume, text="額度用完後自動續跑").pack(side="left", padx=px(0, 8))
        hours = ttk.Spinbox(resume, from_=0, to=168, increment=0.5, textvariable=self.quota_resume_hours, width=6)
        hours.pack(side="left")
        hours.bind("<FocusOut>", lambda _event: self.app.save_settings())
        self.controls.append(hours)
        ttk.Label(resume, text="小時後（0 為關閉）").pack(side="left", padx=px(4, 0))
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
        wrap_to_width(ttk.Label(box, textvariable=self.account_message, wraplength=px(560), justify="left")).pack(
            fill="x", pady=px(4, 0))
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
        self.account_tree.configure(height=min(6, max(2, len(self.accounts))))  # No empty rows for one account.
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
