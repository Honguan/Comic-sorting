"""Shared Tk test helpers: one interpreter per test class, and condition-based waits."""
import time
import tkinter as tk
import unittest


def _transparent(init):
    def create(self, *args, **kwargs):
        init(self, *args, **kwargs)
        # Windows still map and get real geometry for the tests, but never flash on the user's screen.
        self.wm_attributes("-alpha", 0.0)
    return create


# Importing this module hides every Tk window the tests (and the app code under test) create.
tk.Tk.__init__ = _transparent(tk.Tk.__init__)
tk.Toplevel.__init__ = _transparent(tk.Toplevel.__init__)


def wait_until(root, condition, timeout=3, waiting_for="condition"):
    """Fail right here on timeout, so a later, unrelated assertion is not blamed for a slow wait."""
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() >= deadline:
            raise AssertionError(f"timed out after {timeout}s waiting for {waiting_for}")
        root.update()
        time.sleep(.01)


class SharedTkTestCase(unittest.TestCase):
    """Each test gets a fresh Toplevel; creating and destroying a whole Tk per test cost about 0.35 s."""

    @classmethod
    def setUpClass(cls):
        cls.tk_root = tk.Tk()
        cls.tk_root.withdraw()

    @classmethod
    def tearDownClass(cls):
        cls.tk_root.destroy()

    def new_window(self):
        return tk.Toplevel(self.tk_root)

    def close_window(self, window):
        """Cancel every pending after() of the shared interpreter, then destroy the test's window."""
        for handle in self.tk_root.tk.call("after", "info"):
            self.tk_root.tk.call("after", "cancel", handle)
        if window.winfo_exists():
            window.update_idletasks()
            window.destroy()
