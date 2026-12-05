"""Animated zoom of a horizontal Panedwindow's first sash: hide the left pane, then restore it."""
import math
import time


class PaneZoom:
    def __init__(self, panes, root, on_settled):
        """on_settled() runs after the sash stops so wrapped labels and columns re-measure once."""
        self.panes, self.root, self.on_settled = panes, root, on_settled
        self.restore_ratio = None  # Left-pane width ratio to return to while zoomed, else None.
        self.last_ratio = None
        self.after = None  # Pending animation frame; layout code waits while it is set.
        self.velocity = 0.0
        panes.bind("<ButtonPress-1>", self.cancel, add="+")
        # Keep the left pane hidden when the window resizes while zoomed.
        panes.bind("<Configure>", lambda _event: panes.sashpos(0, 0)
                   if self.restore_ratio is not None and self.after is None else None, add="+")

    @property
    def zoomed(self):
        return self.restore_ratio is not None

    @property
    def animating(self):
        return self.after is not None

    def toggle(self):
        if self.restore_ratio is None:
            if self.after is None:
                self.last_ratio = self.panes.sashpos(0) / max(1, self.panes.winfo_width())
            self.restore_ratio = self.last_ratio or .30
            target = 0
        else:
            target = round(self.restore_ratio * self.panes.winfo_width())
            self.restore_ratio = None
        self.animate(target)

    def cancel(self, _event=None):
        if self.after is not None:
            self.root.after_cancel(self.after)
            self.after = None
        self.velocity = 0.0
        self.restore_ratio = None
        self.on_settled()

    def animate(self, target):
        panes = self.panes
        if self.after is not None:
            self.root.after_cancel(self.after)
        else:
            self.velocity = 0.0
        position, previous = float(panes.sashpos(0)), time.monotonic()
        ratio = target / max(1, panes.winfo_width())
        if not panes.winfo_ismapped():
            panes.sashpos(0, target)
            self.after = None
            self.velocity = 0.0
            return

        def step():
            nonlocal position, previous
            now = time.monotonic()
            delta, previous = max(0, now - previous), now
            goal = round(ratio * panes.winfo_width())
            # Critically damped motion preserves velocity when the target reverses.
            offset = position - goal
            impulse = self.velocity + 34 * offset
            decay = math.exp(-34 * delta)
            position = goal + (offset + impulse * delta) * decay
            self.velocity = (self.velocity - 34 * impulse * delta) * decay
            bounded = min(panes.winfo_width(), max(0, position))
            if bounded != position:
                position, self.velocity = bounded, 0.0
            if abs(position - goal) < .5 and abs(self.velocity) < 12:
                panes.sashpos(0, goal)
                self.after = None
                self.velocity = 0.0
                self.on_settled()
                return
            if panes.sashpos(0) != round(position):
                panes.sashpos(0, round(position))
            delay = max(1, 16 - round((time.monotonic() - now) * 1000))
            self.after = self.root.after(delay, step)
        step()
