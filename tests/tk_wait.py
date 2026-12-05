"""Shared Tk test wait: pump events until a condition holds, and fail loudly on timeout."""
import time


def wait_until(root, condition, timeout=3, waiting_for="condition"):
    """Fail right here on timeout, so a later, unrelated assertion is not blamed for a slow wait."""
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() >= deadline:
            raise AssertionError(f"timed out after {timeout}s waiting for {waiting_for}")
        root.update()
        time.sleep(.01)
