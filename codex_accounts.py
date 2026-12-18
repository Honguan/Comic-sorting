"""Codex accounts for BallonsTranslator: one config folder per account, switched when the quota runs out.

The default account ("") is the folder of the BT config itself; added accounts live in
`<config folder>/comic-sorting-accounts/<id>`. BT keeps and refreshes each account's credentials there.
"""
from collections import deque
from datetime import datetime
import json
from pathlib import Path
import shutil
import subprocess
import uuid

import bt_adapter
from app_logging import logger, redact

FOLDER = "comic-sorting-accounts"
RELOGIN = "relogin"  # Stop mark for an account BT reported signed out; cleared by choosing it again.


def new_folder(config):
    return Path(config).resolve().parent / FOLDER / uuid.uuid4().hex[:8]


def run(installation, python, action, directory, on_url=None):
    """Sign in to (returning the account's label) or out of the account in `directory` with BT's own code."""
    line, root, env = bt_adapter.account_command(installation, python, action, directory)
    process = subprocess.Popen(line, cwd=root, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    label, recent = None, deque(maxlen=8)
    with process:
        for text in process.stdout:
            text = text.rstrip()
            if text.startswith("URL ") and on_url is not None:
                on_url(text[4:])
            elif text.startswith("ACCOUNT "):
                label = json.loads(text[8:])
            elif text:
                recent.append(redact(text))
    logger.info("codex_account_%s exit=%s folder=%s", action, process.returncode, directory)
    if process.returncode or (action == "login" and label is None):
        raise RuntimeError("\n".join(recent) or f"BallonsTranslator 結束代碼 {process.returncode}")
    return label


def remove(installation, python, directory):
    """Sign out (BT also drops the account's key) and delete the account folder."""
    run(installation, python, "logout", directory)
    shutil.rmtree(directory)


def signed_in(directory):
    """BT keeps a signed-in account's credentials here and deletes them when it signs out."""
    return (Path(directory) / "codex" / "http-auth.json").is_file()


def available(limits, account, now):
    """True without a stop mark or once a quota wait is over; unreadable times count as over."""
    value = limits.get(account)
    if value is None:
        return True
    if value == RELOGIN:
        return False
    try:
        return datetime.fromisoformat(value) <= now
    except (TypeError, ValueError):
        return True


def spread(accounts, active, limits, now, count, usable=lambda account: True):
    """An account for each of `count` translators: usable ones from the active account on, reused in turn.

    Separate accounts spend separate quotas and do not refresh one sign-in from several BTs at once."""
    first = pick(accounts, active, limits, now, usable)
    start = accounts.index(first)
    ordered = [account for account in accounts[start:] + accounts[:start]
               if available(limits, account, now) and usable(account)] or [first]
    return [ordered[slot % len(ordered)] for slot in range(count)]


def pick(accounts, active, limits, now, usable=lambda account: True):
    """The active account when usable, else the next usable one in list order, else the active one."""
    if active not in accounts:
        active = accounts[0]
    start = accounts.index(active)
    ordered = accounts[start:] + accounts[:start]
    return next((account for account in ordered if available(limits, account, now) and usable(account)), active)
