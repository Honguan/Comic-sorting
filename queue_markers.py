"""Disk-backed chapter checkpoints: preprocessing and clean-translation markers."""
import bt_adapter
from comic_core import PREPARED_MARKER as MARKER, TRANSLATED_MARKER as TRANSLATED, UNFINISHED_MARKER as UNFINISHED, load_json, save_json

READY = ("pending", "prepared", "skipped")


def signature(path):
    stat = path.stat()
    if not stat.st_size:
        raise ValueError("Empty preprocessing artifact")
    return [stat.st_size, stat.st_mtime_ns]


def _sources_match(marker_file, sources):
    try:
        marker = load_json(marker_file, {}, strict=True)
        return marker.get("version") == 2 and marker.get("sources") == {p.name: signature(p) for p in sources}
    except (OSError, ValueError, TypeError, AttributeError):
        return False


def prepared(path, sources):
    """Preprocessing finished for these exact source images and every page has its inpainted image."""
    return _sources_match(path / MARKER, sources) and bt_adapter.preprocessed(path, sources)


def mark_prepared(path, sources):
    save_json(path / MARKER, dict(version=2, sources={p.name: signature(p) for p in sources}))


def invalidate_prepared(path):
    (path / MARKER).unlink(missing_ok=True)


def mark_unfinished(path):
    """BT is about to rewrite this chapter: its result images are not a translation until a run ends cleanly."""
    (path / UNFINISHED).touch()


def clear_unfinished(path):
    (path / UNFINISHED).unlink(missing_ok=True)


def unfinished(path):
    return (path / UNFINISHED).exists()


def only_preprocessed(path, results):
    """Preprocessing also saves result images, without text: any older than its marker was never translated."""
    try:
        finished = (path / MARKER).stat().st_mtime_ns
    except FileNotFoundError:
        return False
    return any(image.stat().st_mtime_ns <= finished for image in results)


def translated(path, sources):
    """True when the last whole-chapter translation finished cleanly for these exact source images."""
    return _sources_match(path / TRANSLATED, sources)


def mark_translated(path, sources):
    save_json(path / TRANSLATED, dict(version=2, sources={p.name: signature(p) for p in sources}))


def invalidate_translated(path):
    (path / TRANSLATED).unlink(missing_ok=True)
