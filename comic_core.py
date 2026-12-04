"""Filesystem operations shared by the comic sorting UI and translation queue."""

import hashlib
import io
import json
import os
import re
import shutil
import stat
import tempfile
import time
import zipfile
from collections import Counter
from decimal import Decimal
from pathlib import Path

from ui_language import tr


IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp"}
WEBP_QUALITY = 90  # Visually lossless for translated pages at a fraction of PNG size.
WORK_FOLDER_NAMES = {"mask", "inpainted"}
FOLDER_KINDS = {"chapter": "單一章節", "merged": "整合資料夾"}


def natural_sort_key(value):
    return tuple(int(part) if part.isdigit() else part.casefold()
                 for part in re.split(r"(\d+)", str(value)))


def chapter_number(name):
    match = re.search(r"\d+(?:\.\d+)?", name)
    return Decimal(match.group()) if match else None


def chapter_range(name):
    """Recognize the app's range naming, including legacy spacing/dash variants."""
    match = re.fullmatch(r"Chapter\s+(\d+(?:\.\d+)?)\s*[-–—~～]\s*(\d+(?:\.\d+)?)", name.strip(), re.I)
    return (Decimal(match[1]), Decimal(match[2])) if match else None


def folder_kind(name):
    return "merged" if chapter_range(name) is not None else "chapter"


def aggregate_output(selected):
    """Validate non-overlapping inputs before deriving the merged folder name."""
    parent = Path(selected[0][0]).parent.resolve()
    end = None
    for path, name, start in selected:
        span = chapter_range(name)
        last = span[1] if span else start
        if Path(path).parent.resolve() != parent:
            raise ValueError(tr("整合時請只選擇同一系列的章節"))
        if last < start or (end is not None and start <= end):
            raise ValueError(tr("章節範圍重疊或順序錯誤：{0}。請只選擇不重疊的來源章節。").format(name))
        end = last
    return parent / f"Chapter {selected[0][2]}-{end}"


def image_files(folder):
    folder = Path(folder)
    if not folder.is_dir():
        return []
    with os.scandir(folder) as entries:
        images = [Path(entry.path) for entry in entries
                  if entry.is_file(follow_symlinks=False)
                  and Path(entry.name).suffix.casefold() in IMAGE_EXTENSIONS]
    return sorted(images,
                  key=lambda path: natural_sort_key(path.name))


def translations_complete(sources, translated, selected=None):
    """Allow extension changes only when the source basename is unambiguous."""
    def stem(path):
        return (os.path.splitext(path.name)[0] if isinstance(path, os.DirEntry) else path.stem).casefold()
    counts = Counter(stem(path) for path in sources)
    names = {path.name.casefold() for path in translated}
    stems = {stem(path) for path in translated}
    return all(path.name.casefold() in names or
               (counts[stem(path)] == 1 and stem(path) in stems)
               for path in (sources if selected is None else selected))


def duplicate_stems(images):
    """Names sharing a basename; translated output is PNG, so they overwrite each other."""
    groups = {}
    for path in images:
        groups.setdefault(path.stem.casefold(), []).append(path.name)
    return [names for names in groups.values() if len(names) > 1]


def image_count(folder):
    folder = Path(folder)
    if not folder.is_dir():
        return 0
    with os.scandir(folder) as entries:
        return sum(entry.is_file(follow_symlinks=False)
                   and os.path.splitext(entry.name)[1].casefold() in IMAGE_EXTENSIONS
                   for entry in entries)


def newest_per_page(images, sources):
    """BallonsTranslator saves <page stem><save format>; after a format change keep only each page's newest file."""
    shared = {stem for stem, count in Counter(path.stem.casefold() for path in sources).items() if count > 1}
    newest = {}
    for path in images:
        stem = path.stem.casefold()
        old = newest.setdefault(stem, path)
        if old is not path and stem not in shared and path.stat().st_mtime_ns > old.stat().st_mtime_ns:
            newest[stem] = path
    return [path for path in images if path.stem.casefold() in shared or newest[path.stem.casefold()] is path]


def translation_status(chapter_folder, *, source_images=None):
    result = Path(chapter_folder) / "result"
    if not result.is_dir():
        result = next((child for child in Path(chapter_folder).iterdir()
                       if child.name.casefold() == "result" and child.is_dir()), result)
    if not result.is_dir() or is_link_or_junction(result):
        return tr("未翻譯"), []
    images = image_files(result)
    if images:
        sources = image_files(chapter_folder) if source_images is None else source_images
        images = newest_per_page(images, sources)
        if not translations_complete(sources, images):
            return tr("部分翻譯"), images
    return (tr("可匯出") if images else tr("結果為空")), images


def updated_at(folder, images):
    latest = Path(folder).stat().st_mtime
    groups = {}
    for image in images:
        groups.setdefault(image.parent, set()).add(image.name)
    for parent, names in groups.items():
        # DirEntry reuses enumeration metadata on Windows, avoiding per-image I/O.
        with os.scandir(parent) as entries:
            for entry in entries:
                if entry.name in names:
                    latest = max(latest, entry.stat().st_mtime)
                    names.remove(entry.name)
        for name in names:
            latest = max(latest, (parent / name).stat().st_mtime)
    return latest


def folder_size(folder):
    total = 0
    pending = [os.fspath(folder)]
    while pending:
        try:
            current = pending.pop()
            if is_link_or_junction(current):
                continue
            entries = os.scandir(current)
        except OSError:
            continue
        with entries:
            for entry in entries:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(entry.path)
                    elif entry.is_file(follow_symlinks=False):
                        total += entry.stat(follow_symlinks=False).st_size
                except OSError:
                    # ponytail: unreadable files are omitted; report them if size auditing is needed.
                    pass
    return total


def format_size(size):
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{int(value)} B" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024


def summarize_names(names):
    preview = ", ".join(names[:10])
    return preview if len(names) <= 10 else tr("{0}\n…共 {1} 個章節").format(preview, len(names))


def is_link_or_junction(path):
    info = path.stat(follow_symlinks=False) if isinstance(path, os.DirEntry) else Path(path).lstat()
    return bool(stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _check_cleanup_path(path, root):
    if is_link_or_junction(path):
        raise ValueError(tr("{0}: 不清理符號連結").format(path))
    if not path.resolve().is_relative_to(root):
        raise ValueError(tr("不允許刪除系列目錄外或符號連結資料夾"))


def delete_manga_folder(folder, root):
    """Recycle one folder strictly below the scanned root, rejecting linked paths."""
    root = Path(root).resolve()
    folder = Path(os.path.abspath(folder))
    if folder == root or not folder.is_relative_to(root):
        raise ValueError(tr("只能刪除漫畫路徑內的系列或章節，不能刪除漫畫根目錄"))
    current = folder
    while True:
        _check_cleanup_path(current, root)
        if current == root:
            break
        current = current.parent
    if not folder.is_dir():
        raise ValueError(tr("來源不是資料夾"))

    def fail(error):
        raise error

    for current, directories, files in os.walk(folder, onerror=fail):
        for name in directories + files:
            _check_cleanup_path(Path(current) / name, root)
    _check_cleanup_path(folder, root)
    from windows_recycle import recycle_folder
    recycle_folder(folder)


def validate_cleanup_export(chapter, komga_root, state):
    """Require a complete, unchanged export before removing preprocessing data."""
    if not komga_root:
        raise ValueError(tr("請先匯出並驗證 CBZ，再清理前處理資料"))
    chapter, komga_root = Path(chapter), Path(komga_root).resolve()
    status, images = translation_status(chapter)
    if status != tr("可匯出"):
        raise ValueError(tr("尚未完整翻譯，保留前處理資料"))
    archive = output_path_for(komga_root, chapter.parent, chapter)
    record = state.get(f"{chapter.parent.name}/{chapter.name}", {})
    if (not isinstance(record, dict) or not isinstance(record.get("source"), str)
            or not isinstance(record.get("output"), str)
            or Path(record["source"]).resolve() != images[0].parent.resolve()
            or Path(record["output"]).resolve() != archive.resolve()
            or record.get("fingerprint") != source_fingerprint(images)["fingerprint"]):
        raise ValueError(tr("未找到相符的匯出紀錄，保留前處理資料"))
    _check_cleanup_path(archive, komga_root)
    info = archive.stat()
    archive_stat = [info.st_size, info.st_mtime_ns]
    if record.get("outputStat") != archive_stat:
        raise ValueError(tr("CBZ 已變更，請重新匯出後再清理"))
    if any(source.stat().st_mtime_ns > info.st_mtime_ns for source in image_files(chapter)):
        raise ValueError(tr("來源或前處理資料已更新，請重新匯出後再清理"))
    def fail(error):
        raise error

    for folder in chapter.iterdir():
        if folder.name.casefold() not in WORK_FOLDER_NAMES:
            continue
        _check_cleanup_path(folder, chapter.resolve())
        for current, directories, files in os.walk(folder, onerror=fail):
            for name in directories + files:
                candidate = Path(current) / name
                _check_cleanup_path(candidate, chapter.resolve())
                if candidate.stat().st_mtime_ns > info.st_mtime_ns:
                    raise ValueError(tr("來源或前處理資料已更新，請重新匯出後再清理"))
    validate_cbz(archive, images, record.get("webp", False))
    current = archive.stat()
    if ([current.st_size, current.st_mtime_ns] != archive_stat
            or source_fingerprint(images)["fingerprint"] != record["fingerprint"]):
        raise ValueError(tr("匯出資料在檢查期間變更，已停止清理"))
    return info.st_mtime_ns


def clear_work_folders(root, komga_root=None, include_result=False):
    root = Path(root)
    root_resolved = root.resolve()
    targets = []
    removed = 0
    errors = []

    def report(error):
        errors.append(str(error))

    try:
        _check_cleanup_path(root, root_resolved)
    except (OSError, ValueError) as error:
        return 0, 0, [str(error)]
    for current, directory_names, _ in os.walk(root, onerror=report):
        for name in directory_names[:]:
            folder = Path(current) / name
            matched = name.casefold() in WORK_FOLDER_NAMES or (include_result and name.casefold() == "result")
            if matched:
                targets.append(folder)
            try:
                _check_cleanup_path(folder, root_resolved)
            except (OSError, ValueError) as error:
                if not matched:
                    report(error)
                directory_names.remove(name)
                continue
            if matched:
                directory_names.remove(name)
    try:
        state = load_json(Path(komga_root) / ".comic-sorting-state.json", {}, strict=True) if komga_root else {}
    except (OSError, ValueError) as error:
        return len(targets), 0, [str(error)]
    checked = {}
    for folder in targets:
        try:
            _check_cleanup_path(folder, root_resolved)
            children = list(folder.iterdir())
            if not children:
                continue
            chapter = folder.parent
            if chapter not in checked:
                try:
                    checked[chapter] = validate_cleanup_export(chapter, komga_root, state)
                except (OSError, ValueError, zipfile.BadZipFile) as error:
                    checked[chapter] = None
                    errors.append(f"{chapter}: {error}")
            if checked[chapter] is None:
                continue
        except (OSError, ValueError) as error:
            errors.append(f"{folder}: {error}")
            continue
        for child in children:
            try:
                _check_cleanup_path(child, root_resolved)
                if child.is_dir():
                    # Validate the whole subtree before recursive deletion, including junctions.
                    def fail(error):
                        raise error

                    for current, directories, files in os.walk(child, onerror=fail):
                        for name in directories + files:
                            _check_cleanup_path(Path(current) / name, root_resolved)
                    shutil.rmtree(child)
                else:
                    child.unlink()
                removed += 1
            except (OSError, ValueError) as error:
                errors.append(f"{child}: {error}")
    return len(targets), removed, errors


def chapter_export_verified(chapter, komga_root, state):
    """Raise unless the chapter's current images were exported, even if result was cleared since."""
    chapter = Path(chapter)
    record = state.get(f"{chapter.parent.name}/{chapter.name}")
    if isinstance(record, dict) and record.get("originalFingerprint") == source_fingerprint(image_files(chapter))["fingerprint"]:
        _, images = translation_status(chapter)
        if not images or record.get("fingerprint") == source_fingerprint(images)["fingerprint"]:
            return
    if isinstance(record, dict) and "originalFingerprint" in record:
        # Source or result changed since export; mtime checks below can tie within one timestamp tick.
        raise ValueError(tr("來源或前處理資料已更新，請重新匯出後再清理"))
    validate_cleanup_export(chapter, komga_root, state)  # Exports recorded before originalFingerprint existed.


def remove_completed_series(series, komga_root, root):
    """Recycle a series folder only when every chapter in it has a verified export."""
    series = Path(series)
    state = load_json(Path(komga_root) / ".comic-sorting-state.json", {}, strict=True)
    if image_files(series):
        raise ValueError(tr("作品資料夾內有不屬於章節的圖片，保留作品"))
    chapters = []
    for folder in sorted(series.iterdir()):
        if not folder.is_dir() or folder.name.startswith("."):
            continue
        _check_cleanup_path(folder, series.resolve())
        if image_files(folder) or any(child.is_dir() and child.name.casefold() == "result" for child in folder.iterdir()):
            if chapter_number(folder.name) is None:
                # The library never lists it as a chapter, so it can never be exported: say so plainly.
                raise ValueError(tr("{0} 不是章節資料夾（名稱沒有數字），保留作品").format(folder.name))
            chapters.append(folder)
    if not chapters:
        raise ValueError(tr("作品資料夾內沒有章節，保留作品"))
    for chapter in chapters:
        try:
            chapter_export_verified(chapter, komga_root, state)
        except (OSError, ValueError, zipfile.BadZipFile) as error:
            raise ValueError(tr("{0} 尚未完成匯出驗證，保留作品：{1}").format(chapter.name, error)) from error
    if os.path.abspath(series.parent) != os.path.abspath(root):
        raise ValueError(tr("只能刪除漫畫路徑內的系列或章節，不能刪除漫畫根目錄"))
    # Callers pass a direct child of root; rebuild it on the resolved root so 8.3 short names still match.
    delete_manga_folder(Path(root).resolve() / series.name, root)
    return len(chapters)


def remove_aggregated_folders(chapters, start_idx, end_idx, output, keep_last=True):
    output = Path(output)
    output_resolved = output.resolve()
    parent = output.parent.resolve()
    selected = [Path(item[0]) for item in chapters[start_idx:end_idx + 1]]
    removed = []
    errors = []
    for folder in selected[:-1] if keep_last else selected:
        try:
            resolved = folder.resolve()
            if resolved == output_resolved:
                continue
            if resolved.parent != parent or folder.is_symlink():
                raise ValueError(tr("不允許刪除系列目錄外或符號連結資料夾"))
            if not folder.exists():
                continue
            if not folder.is_dir():
                raise ValueError(tr("來源不是資料夾"))
            shutil.rmtree(folder)
            removed.append(folder.name)
        except (OSError, ValueError) as error:
            errors.append(f"{folder}: {error}")
    return removed, errors


def source_fingerprint(images):
    details = []
    latest = 0
    for image in images:
        stat = image.stat()
        latest = max(latest, stat.st_mtime_ns)
        details.append((image.name, stat.st_size, stat.st_mtime_ns))
    encoded = json.dumps(details, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return {
        "count": len(images),
        "latestWriteTime": latest,
        "fingerprint": hashlib.sha256(encoded).hexdigest(),
    }


def output_path_for(komga_root, series_path, chapter_path):
    return Path(komga_root) / Path(series_path).name / f"{Path(chapter_path).name}.cbz"


WEBP_SOURCES = {".png", ".jpg", ".jpeg"}


def cbz_names(images, webp=False):
    """Archive entry names; with webp, PNG/JPG pages are stored as <stem>.webp."""
    names = [f"{path.stem}.webp" if webp and path.suffix.casefold() in WEBP_SOURCES else path.name
             for path in images]
    if len({name.casefold() for name in names}) != len(names):
        raise ValueError(tr("轉成 WebP 後頁面名稱重複，請改名後再匯出"))
    return names


def webp_bytes(image):
    from PIL import Image
    with Image.open(image) as picture:
        if picture.mode not in ("RGB", "RGBA"):
            alpha = picture.mode in ("LA", "PA") or "transparency" in picture.info
            picture = picture.convert("RGBA" if alpha else "RGB")
        buffer = io.BytesIO()
        picture.save(buffer, "WEBP", quality=WEBP_QUALITY, method=4)
    return buffer.getvalue()


def validate_cbz(archive, expected_images, webp=False):
    expected = cbz_names(expected_images, webp)
    with zipfile.ZipFile(archive, "r") as cbz:
        names = cbz.namelist()
        if cbz.testzip() is not None:
            raise ValueError(tr("CBZ 內容損壞"))
    if names != expected:
        raise ValueError(tr("CBZ 圖片數量、順序或名稱不符"))
    if any(Path(name).name != name or Path(name).suffix.casefold() not in IMAGE_EXTENSIONS
           for name in names):
        raise ValueError(tr("CBZ 含有子資料夾或非圖片檔案"))


def _replace_file(source, target):
    # Windows readers or a pending deletion can briefly block atomic replacement.
    for attempt in range(6):
        try:
            os.replace(source, target)
            return
        except OSError as error:
            if getattr(error, "winerror", None) not in (5, 32, 33) or attempt == 5:
                raise
            time.sleep(0.02 * 2 ** attempt)


def create_cbz(images, output, progress=None, webp=False):
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(dir=output.parent, prefix=f".{output.name}.", suffix=".tmp")
    os.close(descriptor)
    temporary = Path(name)
    try:
        with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_STORED) as cbz:
            for index, (image, name) in enumerate(zip(images, cbz_names(images, webp)), 1):
                if name == image.name:
                    cbz.write(image, name)
                else:
                    cbz.writestr(name, webp_bytes(image))
                if progress:
                    progress(index, len(images))
        validate_cbz(temporary, images, webp)
        _replace_file(temporary, output)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def load_json(path, default, *, strict=False):
    try:
        with open(path, "r", encoding="utf-8-sig") as file:
            value = json.load(file)
            if strict and not isinstance(value, type(default)):
                raise ValueError("Unexpected JSON root type")
            return value if isinstance(value, type(default)) else default
    except FileNotFoundError:
        return default
    except (OSError, ValueError):
        if strict:
            raise ValueError(tr("無法讀取 JSON：{0}。請檢查權限與內容，或還原備份後再試；原檔未變更。").format(path)) from None
        return default


def save_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            json.dump(data, file, ensure_ascii=False, indent=2)
        _replace_file(temporary, path)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def export_chapter(series_path, chapter_path, komga_root, state, skip_unchanged=True,
                   progress=None, webp=False):
    chapter_path, komga_root = Path(chapter_path).resolve(), Path(komga_root).resolve()
    if chapter_path.is_relative_to(komga_root) or komga_root.is_relative_to(chapter_path):
        raise ValueError(tr("匯出與漫畫路徑不可互相包含"))
    status, images = translation_status(chapter_path)
    if status != tr("可匯出"):
        raise ValueError(status)
    output = output_path_for(komga_root, series_path, chapter_path)
    key = f"{Path(series_path).name}/{Path(chapter_path).name}"
    fingerprint = source_fingerprint(images)
    # Lets a later series cleanup prove the export after result images are cleared.
    original = source_fingerprint(image_files(chapter_path))["fingerprint"]
    previous = state.get(key, {})
    if not isinstance(previous, dict):
        previous = {}
    source = images[0].parent.resolve()
    if previous.get("source") and Path(previous["source"]).resolve() != source:
        raise ValueError(tr("輸出已屬於其他來源，請改用不同的 Komga 路徑或系列名稱：{0}").format(output))
    if (skip_unchanged and output.is_file() and previous.get("fingerprint") == fingerprint["fingerprint"]
            and previous.get("webp", False) == webp):
        info = output.stat()
        output_stat = [info.st_size, info.st_mtime_ns]
        if "outputStat" not in previous:
            try:
                validate_cbz(output, images, webp)
                previous["outputStat"] = output_stat
            except (OSError, ValueError, zipfile.BadZipFile):
                pass  # Rebuild damaged archives from the unchanged source images.
        if previous.get("outputStat") == output_stat:
            previous.setdefault("originalFingerprint", original)
            return "skipped", output
    action = "updated" if output.exists() else "created"
    create_cbz(images, output, progress, webp)
    info = output.stat()
    state[key] = {
        "source": str(source),
        "output": str(output),
        "outputStat": [info.st_size, info.st_mtime_ns],
        "originalFingerprint": original,
        "webp": webp,
        **fingerprint,
    }
    return action, output




def _library_directories(base_path):
    base = Path(base_path)
    if is_link_or_junction(base):
        return
    pending = [(base, None)]
    while pending:
        folder, directory = pending.pop()
        with os.scandir(folder) as listing:
            entries = list(listing)
        directories = [entry for entry in entries if entry.is_dir()]
        files = [entry for entry in entries if not entry.is_dir()]
        modified = directory.stat(follow_symlinks=False).st_mtime if directory else folder.stat().st_mtime
        yield folder, directories, files, modified
        pending.extend((Path(entry.path), entry) for entry in reversed(directories)
                       if entry.name.casefold() not in {"result", "inpainted", "mask"}
                       and not (entry.name.casefold().startswith(".chapter ")
                                and entry.name.casefold().endswith((".tmp", ".backup")))
                       and not is_link_or_junction(entry))


def get_folders_with_numbers(base_path):
    base = Path(base_path)
    folders = []
    for folder, directories, files, _modified in _library_directories(base):
        number = chapter_number(folder.name)
        has_result = any(entry.name.casefold() == "result" for entry in directories)
        has_images = any(os.path.splitext(entry.name)[1].casefold() in IMAGE_EXTENSIONS for entry in files)
        if folder != base and number is not None and (has_result or has_images):
            folders.append((str(folder), folder.name, number))
    return sorted(folders, key=lambda item: (
        natural_sort_key(str(Path(item[0]).parent.relative_to(base))),
        item[2], natural_sort_key(item[1])))


def _chapter_inventory(chapter, directories, files, modified):
    """Read source/result names, size, and timestamps from the same enumeration."""
    sources, translated = [], []
    latest = {'source': modified, 'result': modified}
    total = 0
    result = next((entry for entry in directories if entry.name.casefold() == 'result'
                   and not is_link_or_junction(entry)), None)
    pending = [(None, files, 'source')]
    pending.extend((entry, None, 'result' if entry is result else None) for entry in directories
                   if not is_link_or_junction(entry))
    while pending:
        directory, entries, role = pending.pop()
        if entries is None:
            try:
                with os.scandir(directory.path) as listing:
                    entries = list(listing)
            except OSError:
                if role == 'result':
                    raise
                continue
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    if not is_link_or_junction(entry):
                        pending.append((entry, None, None))
                elif entry.is_file(follow_symlinks=False) and not is_link_or_junction(entry):
                    info = entry.stat(follow_symlinks=False)
                    total += info.st_size
                    if role and os.path.splitext(entry.name)[1].casefold() in IMAGE_EXTENSIONS:
                        (sources if role == 'source' else translated).append(entry)
                        latest[role] = max(latest[role], info.st_mtime)
            except OSError:
                if role:
                    raise
    status = (tr('可匯出') if translations_complete(sources, translated) else tr('部分翻譯')) if translated else tr('結果為空') if result else tr('未翻譯')
    return sources, translated, status, total, latest['result' if result else 'source']


def scan_folder_data(base, progress=None):
    base = Path(base)
    folders = []
    series_groups = {}
    chapter_updates = {}
    chapter_sizes = {}
    ready_chapters = set()
    details = {}
    page_counts = {}
    for chapter, directories, files, modified in _library_directories(base):
        number = chapter_number(chapter.name)
        if chapter == base or number is None or not (any(entry.name.casefold() == 'result' for entry in directories)
                or any(os.path.splitext(entry.name)[1].casefold() in IMAGE_EXTENSIONS for entry in files)):
            continue
        folder_path, folder_name = str(chapter), chapter.name
        folders.append((folder_path, folder_name, number))
        sources, translated, status, size, latest = _chapter_inventory(chapter, directories, files, modified)
        page_counts[chapter] = len(sources)
        if status == tr("可匯出"):
            detail = tr("{0} 張翻譯圖片｜可匯出").format(len(translated))
            ready_chapters.add(chapter)
        elif status == tr("結果為空"):
            detail = tr("結果資料夾為空")
        elif status == tr("部分翻譯"):
            detail = tr("{0} 張翻譯圖片｜部分翻譯").format(len(translated))
        else:
            detail = tr("{0} 張圖片｜未翻譯").format(len(sources))
        chapter_updates[chapter] = latest
        chapter_sizes[chapter] = size
        details[chapter] = detail
        series_groups.setdefault(chapter.parent, []).append(
            (str(chapter), folder_name, number))
        if progress and len(folders) % 128 == 0:
            progress(len(folders))
    folders.sort(key=lambda item: (natural_sort_key(str(Path(item[0]).parent.relative_to(base))),
                                  item[2], natural_sort_key(item[1])))
    for chapters in series_groups.values():
        chapters.sort(key=lambda item: (item[2], natural_sort_key(item[1])))
    return (folders, series_groups, chapter_updates, chapter_sizes,
            ready_chapters, details, page_counts)


def aggregate_folders(chapters, start_idx, end_idx, progress=None):
    selected = chapters[start_idx:end_idx + 1]
    output = aggregate_output(selected)
    if len(selected) == 1 and Path(selected[0][0]).resolve() == output:
        return output
    sources = []
    for folder_path, _, _ in selected:
        images = image_files(folder_path)
        if not images:
            raise ValueError(tr("來源沒有可整合的圖片：{0}").format(folder_path))
        sources.extend(images)
    temporary = output.with_name(f".{output.name}.tmp")
    backup = output.with_name(f".{output.name}.backup")
    if temporary.exists():
        shutil.rmtree(temporary)
    if backup.exists():
        if output.exists():
            shutil.rmtree(backup)
        else:
            os.replace(backup, output)
    if output.exists() and not output.is_dir():
        raise ValueError(tr("輸出路徑不是資料夾：{0}").format(output))
    temporary.mkdir()
    try:
        for index, source in enumerate(sources, 1):
            shutil.copy2(source, temporary / f"{index}{source.suffix}")
            if progress:
                progress(index, len(sources))
        if output.exists():
            os.replace(output, backup)
        os.replace(temporary, output)
    except Exception:
        if temporary.exists():
            shutil.rmtree(temporary)
        if backup.exists() and not output.exists():
            os.replace(backup, output)
        raise
    if backup.exists():
        try:
            shutil.rmtree(backup)
        except OSError:
            pass
    return output

