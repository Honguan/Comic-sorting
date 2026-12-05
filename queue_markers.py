"""Disk-backed chapter checkpoints: preprocessing and clean-translation markers."""
import bt_adapter
from comic_core import load_json, save_json

READY = ("pending", "prepared", "skipped")
MARKER = ".comic-sorting-prepared.json"
TRANSLATED = ".comic-sorting-translated.json"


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


def translated(path, sources):
    """True when the last whole-chapter translation finished cleanly for these exact source images."""
    return _sources_match(path / TRANSLATED, sources)


def mark_translated(path, sources):
    save_json(path / TRANSLATED, dict(version=2, sources={p.name: signature(p) for p in sources}))


def invalidate_translated(path):
    (path / TRANSLATED).unlink(missing_ok=True)
