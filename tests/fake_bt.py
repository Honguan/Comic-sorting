"""Stand-in for a BallonsTranslator run: like the real one, it saves every page's result image again."""
import os


def save_results(chapter):
    for image in (chapter / "result").iterdir():
        stat = image.stat()
        # Move the time explicitly: two writes within one clock tick would look like the same file.
        os.utime(image, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))


def translating(diagnostic=None):
    """A run_translation side effect that saves the results and returns `diagnostic`."""
    def run(*_args, chapter, **_kwargs):
        save_results(chapter)
        return diagnostic
    return run
