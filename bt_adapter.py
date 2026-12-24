"""Everything this app knows about BallonsTranslator, limited to its public interface.

Public interface used: `python -m ballontranslator --config <file> --headless --exec_dirs <dir>`,
the headless prompt that reads the next folder from stdin ("exit" quits), the
`finished translating all dirs` log line, tqdm progress lines, the four `module.enable_*`
config flags, and the mask/inpainted/result folders it writes. Check this file after a BT update.

Not public: `ACCOUNT_SCRIPT` drives BT's own Codex account class (sign-in/out; credentials in
`<config dir>/codex/http-auth.json`), so each Comic sorting account is a config directory of its own.
"""
import hashlib
import os
from pathlib import Path
import re
import tempfile

from comic_core import load_json, save_json

STAGES = {"Text Detection": "enable_detect", "OCR": "enable_ocr",
          "Inpaint": "enable_inpaint", "Translation": "enable_translate"}
FINISHED = "finished translating all dirs"
PREPARE_FLAGS = ("enable_detect", "enable_ocr", "enable_inpaint")


def python_path(installation, python=""):
    root = Path(installation).resolve()
    runtimes = (root / "ballontrans_pylibs_win" / "python.exe", root / ".venv" / "Scripts" / "python.exe")
    return (Path(python) if python else next((path for path in runtimes if path.is_file()), runtimes[0])).resolve()


def runtime(installation, python=""):
    """BT's root, Python and the environment it runs with."""
    root = Path(installation).resolve()
    executable = python_path(installation, python)
    if not (root / "ballontranslator" / "__main__.py").is_file() or not executable.is_file():
        raise ValueError("請設定有效的 BallonsTranslator 安裝目錄及其 Python 執行檔")
    env = os.environ.copy()
    env["PATH"] = os.pathsep.join((str(executable.parent), str(executable.parent / "Scripts"), env.get("PATH", "")))
    env["PYTHONIOENCODING"] = "utf-8"
    return root, executable, env


def command(installation, config, python="", chapter=None):
    """The BT command line, its working directory and environment; headless when a chapter is given."""
    root, executable, env = runtime(installation, python)
    config = Path(config).resolve()
    if not config.is_file():
        raise ValueError("請選擇既有 BallonsTranslator config JSON")
    line = [str(executable), "-u", "-m", "ballontranslator", "--config", str(config)]
    if chapter is not None:
        line += ["--headless", "--exec_dirs", folder(chapter)]
    return line, root, env


# Prints "URL <sign-in page>" and then "ACCOUNT <json label>"; BT itself times the sign-in out.
ACCOUNT_SCRIPT = r"""
import json, sys, threading
from ballontranslator.utils import shared
shared.CONFIG_PATH = sys.argv[2]
from ballontranslator.modules.codex import CodexAccount
account = CodexAccount()
if sys.argv[1] == "login":
    account.login(threading.Event(), lambda url: print("URL " + url, flush=True))
    print("ACCOUNT " + json.dumps(account.cached_account_label or ""), flush=True)
else:
    account.logout(threading.Event())
"""


def account_command(installation, python, action, directory):
    """BT's Codex sign-in ("login") or sign-out ("logout") for the account kept in `directory`."""
    root, executable, env = runtime(installation, python)
    config = Path(directory).resolve() / "config.json"  # Only its folder matters to BT here.
    return [str(executable), "-u", "-c", ACCOUNT_SCRIPT, action, str(config)], root, env


def _link(chapter):
    # A stable name keeps BT's per-folder project file the same across runs and phases.
    return Path(tempfile.gettempdir()) / "comic-sorting-bt" / hashlib.sha1(str(chapter).encode()).hexdigest()[:12]


def release(chapter=None):
    """Remove the chapter's junction, or every leftover one without a chapter.

    A temp cleaner that follows links (`del /s`) would delete the pages behind a junction left in place."""
    links = [_link(Path(chapter).resolve())] if chapter is not None else list(_link("").parent.glob("*"))
    for link in links:
        try:
            if os.path.isjunction(link):
                os.rmdir(link)  # Removes only the link.
        except OSError:
            pass  # Still open in BT; the next application start removes it.


def folder(chapter):
    """BT splits folder lists on commas; give it a comma-free junction to such chapters."""
    chapter = Path(chapter).resolve()
    if "," not in str(chapter):
        return str(chapter)
    link = _link(chapter)
    if link.exists() and link.resolve() != chapter:
        os.rmdir(link)  # A junction pointing elsewhere; rmdir removes only the link.
    if not link.exists():
        import _winapi
        link.parent.mkdir(parents=True, exist_ok=True)
        _winapi.CreateJunction(str(chapter), str(link))
    return str(link)


def stages(config):
    """Which BT stages the config enables (BT treats a missing flag as on)."""
    module = load_json(config, {}, strict=True).get("module", {})
    return {name: module.get(flag, True) is not False for name, flag in STAGES.items()}


def phase_config(config, phase, directory):
    """Write a copy of the config that runs only preprocessing or only translation."""
    data = load_json(config, {}, strict=True)
    module = data.setdefault("module", {})
    for flag in PREPARE_FLAGS:
        module[flag] = phase == "prepare"
    module["enable_translate"] = phase == "translate"
    # Same directory: BT resolves account files relative to its config.
    with tempfile.NamedTemporaryFile(dir=directory, prefix=".comic-sorting-" + phase + "-",
                                     suffix=".json", delete=False) as file:
        path = Path(file.name)
    save_json(path, data)
    return path


def preprocessed(chapter, sources):
    """Every page has an inpainted image, so a translate-only run can render it."""
    inpainted = Path(chapter) / "inpainted"
    return bool(sources) and all(any((inpainted / (source.stem + suffix)).is_file() for suffix in (".png", ".jxl"))
                                 for source in sources)


# Marks BT debug lines that stay out of the log and error details.
NOISE = "Codex request fingerprints:"
# BT logs this and then waits forever instead of finishing the folder.
FATAL = "Image translation pipeline stopped"


def is_error(line):
    """A BT error or traceback line; the queue reports these as warnings or failures."""
    # setup_logging catches locked/missing old-log deletion and continues startup.
    if re.fullmatch(r"\[ERROR\s*\]\s+logger:setup_logging:\d+ - \[WinError (?:2|32)\] .*: (['\"])[^\r\n]+\.log\1", line):
        return False
    # Logged before BT's own retry; an exhausted retry logs a separate error.
    if re.match(r"\[ERROR\s*\]\s+trans_llm:_translate:\d+ - Failed to parse matching translation count for prompt:", line):
        return False
    return bool(re.match(r"(?:\[ERROR\s*\]|ERROR\b|Traceback \(most recent call last\))", line))
