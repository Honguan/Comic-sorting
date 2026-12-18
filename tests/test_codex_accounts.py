"""Codex accounts: BT's own sign-in run through a fake BT package, and the switch order."""
from datetime import datetime, timedelta
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

import codex_accounts

FAKE_CODEX = '''
import json
from pathlib import Path
from ballontranslator.utils import shared

class CodexAccount:
    def _path(self):
        return Path(shared.CONFIG_PATH).parent / "codex" / "http-auth.json"

    def login(self, stop, show_url):
        show_url("https://auth.openai.com/oauth/authorize?state=x")
        if "fail" in str(self._path()):
            raise RuntimeError("ChatGPT sign-in timed out. Try signing in again.")
        self._path().parent.mkdir(parents=True, exist_ok=True)
        self._path().write_text(json.dumps({"storage": "system"}))
        self.cached_account_label = "reader@example.com"

    def logout(self, stop):
        self._path().unlink()
'''


class AccountTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        package = self.root / "ballontranslator"
        for name, text in {"__init__.py": "", "__main__.py": "", "utils/__init__.py": "",
                           "utils/shared.py": "CONFIG_PATH = 'config/config.json'\n",
                           "modules/__init__.py": "", "modules/codex.py": textwrap.dedent(FAKE_CODEX)}.items():
            (package / name).parent.mkdir(parents=True, exist_ok=True)
            (package / name).write_text(text, encoding="utf-8")
        self.config = self.root / "config" / "config.json"

    def test_login_and_logout_use_the_account_folder(self):
        folder = codex_accounts.new_folder(self.config)
        self.assertEqual(folder.parent, self.config.parent / codex_accounts.FOLDER)
        urls = []
        label = codex_accounts.run(self.root, sys.executable, "login", folder, urls.append)
        self.assertEqual(label, "reader@example.com")
        self.assertEqual(urls, ["https://auth.openai.com/oauth/authorize?state=x"])
        self.assertTrue((folder / "codex" / "http-auth.json").is_file())
        self.assertFalse((self.config.parent / "codex").exists())  # The default account is untouched.
        codex_accounts.remove(self.root, sys.executable, folder)
        self.assertFalse(folder.exists())

    def test_failed_login_reports_bt_message(self):
        folder = self.config.parent / codex_accounts.FOLDER / "fail"
        with self.assertRaisesRegex(RuntimeError, "sign-in timed out"):
            codex_accounts.run(self.root, sys.executable, "login", folder)
        self.assertFalse((folder / "codex" / "http-auth.json").exists())

    def test_pick_keeps_usable_active_then_moves_to_next_usable(self):
        now = datetime(2026, 12, 16, 12)
        later, earlier = (now + timedelta(hours=1)).isoformat(), (now - timedelta(hours=1)).isoformat()
        accounts = ["", "a", "b"]
        self.assertEqual(codex_accounts.pick(accounts, "a", {}, now), "a")
        self.assertEqual(codex_accounts.pick(accounts, "a", {"a": later}, now), "b")
        self.assertEqual(codex_accounts.pick(accounts, "b", {"b": later}, now), "")  # Wraps around.
        self.assertEqual(codex_accounts.pick(accounts, "a", {"a": earlier}, now), "a")  # Wait is over.
        self.assertEqual(codex_accounts.pick(accounts, "b", dict.fromkeys(accounts, later), now), "b")
        self.assertEqual(codex_accounts.pick(accounts, "gone", {}, now), "")
        self.assertTrue(codex_accounts.available({"a": "not a time"}, "a", now))
        self.assertEqual(codex_accounts.pick(accounts, "a", {"a": later}, now, lambda account: account != "b"), "")
        self.assertEqual(codex_accounts.pick(accounts, "a", {"a": codex_accounts.RELOGIN}, now), "b")

    def test_spread_gives_each_translator_the_next_usable_account(self):
        now = datetime(2026, 12, 16, 12)
        later = (now + timedelta(hours=1)).isoformat()
        accounts = ["", "a", "b"]
        self.assertEqual(codex_accounts.spread(accounts, "a", {}, now, 3), ["a", "b", ""])
        self.assertEqual(codex_accounts.spread(accounts, "a", {}, now, 5), ["a", "b", "", "a", "b"])
        self.assertEqual(codex_accounts.spread(accounts, "", {"a": later}, now, 3), ["", "b", ""])
        self.assertEqual(codex_accounts.spread(accounts, "a", {}, now, 2, lambda account: account != "b"), ["a", ""])
        self.assertEqual(codex_accounts.spread(accounts, "b", dict.fromkeys(accounts, later), now, 2), ["b", "b"])
        self.assertEqual(codex_accounts.spread([""], "", {}, now, 1), [""])


if __name__ == "__main__":
    unittest.main()
