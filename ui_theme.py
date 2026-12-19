"""Notion-style light theme (see DESIGN.md) drawn with ttk's "clam" engine and 10 pt Microsoft JhengHei UI."""
import tkinter as tk
from tkinter import font, ttk

# Layout sizes are written for 96 DPI; apply_theme measures the real ratio once per process.
SCALE = 1.0


def px(*values):
    """Scale 96-DPI pixels: one value returns an int, several return a tuple."""
    scaled = tuple(round(value * SCALE) for value in values)
    return scaled[0] if len(scaled) == 1 else scaled


SEARCH_DELAY = 180  # ms of typing pause before a search box re-filters its list.


def restart_after(widget, handle, delay, callback):
    """Cancel a pending after() handle, if any, and schedule callback afresh; returns the new handle."""
    if handle is not None:
        widget.after_cancel(handle)
    return widget.after(delay, callback)


def autohide(scrollbar):
    """Return a scroll command that shows a gridded scrollbar only while the content overflows."""
    def update(first, last):
        if float(first) <= 0 and float(last) >= 1:
            scrollbar.grid_remove()
        else:
            scrollbar.grid()
        scrollbar.set(first, last)
    return update


class TreeTooltip:
    """Show a row's full tree-column text near the pointer when the column is too narrow for it."""

    def __init__(self, tree, delay=500):
        self.tree, self.delay, self.item, self.after, self.tip = tree, delay, None, None, None
        tree.bind("<Motion>", self.motion, add="+")
        for sequence in ("<Leave>", "<ButtonPress>", "<MouseWheel>"):
            tree.bind(sequence, self.hide, add="+")

    def truncated(self, item):
        bbox = self.tree.bbox(item, "#0")
        if not bbox:
            return False
        depth, parent = 1, self.tree.parent(item)
        while parent:
            depth, parent = depth + 1, self.tree.parent(parent)
        style = ttk.Style(self.tree)
        indent = int(float(style.lookup("Treeview", "indent") or 20))
        measure = font.Font(root=self.tree, font=style.lookup("Treeview", "font") or "TkDefaultFont").measure
        return measure(self.tree.item(item, "text")) + depth * indent > bbox[2]

    def motion(self, event):
        item = self.tree.identify_row(event.y) if self.tree.identify_column(event.x) == "#0" else ""
        if item == self.item:
            return
        self.hide()
        self.item = item
        if item and self.truncated(item):
            self.after = self.tree.after(self.delay, lambda: self.show(event.x_root, event.y_root))

    def show(self, x, y):
        self.after = None
        self.tip = tk.Toplevel(self.tree)
        self.tip.overrideredirect(True)
        self.tip.attributes("-topmost", True)
        ttk.Label(self.tip, text=self.tree.item(self.item, "text"), padding=px(8, 4), background="#ffffff",
                  borderwidth=1, relief="solid").pack()
        self.tip.geometry(f"+{x + px(12)}+{y + px(16)}")

    def hide(self, _event=None):
        if self.after is not None:
            self.tree.after_cancel(self.after)
            self.after = None
        if self.tip is not None:
            self.tip.destroy()
            self.tip = None
        self.item = None


class WidgetTooltip:
    """Show text() near the pointer after the pointer rests on widget; nothing when text() is empty."""

    def __init__(self, widget, text, delay=500):
        self.widget, self.text, self.delay, self.after, self.tip = widget, text, delay, None, None
        widget.bind("<Enter>", self.enter, add="+")
        for sequence in ("<Leave>", "<ButtonPress>"):
            widget.bind(sequence, self.hide, add="+")

    def enter(self, event):
        self.hide()
        self.after = self.widget.after(self.delay, lambda: self.show(event.x_root, event.y_root))

    def show(self, x, y):
        self.after = None
        text = self.text()
        if not text:
            return
        self.tip = tk.Toplevel(self.widget)
        self.tip.overrideredirect(True)
        self.tip.attributes("-topmost", True)
        ttk.Label(self.tip, text=text, padding=px(8, 4), background="#ffffff", borderwidth=1, relief="solid").pack()
        self.tip.geometry(f"+{x + px(12)}+{y + px(16)}")

    def hide(self, _event=None):
        if self.after is not None:
            self.widget.after_cancel(self.after)
            self.after = None
        if self.tip is not None:
            self.tip.destroy()
            self.tip = None


def checkbox_image(root, fill, edge, mark):
    """Draw an anti-aliased rounded checkbox, with a check mark when mark is a color and a gap before the label."""
    from PIL import Image, ImageDraw, ImageTk
    size, ss = px(16), 4  # Supersample, then shrink for smooth edges at any DPI.
    gap = px(6)
    image = Image.new("RGBA", ((size + gap) * ss, size * ss), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((ss // 2, ss // 2, size * ss - ss // 2 - 1, size * ss - ss // 2 - 1),
                           radius=size * ss // 5, fill=fill, outline=edge, width=ss)
    if mark:
        draw.line([(size * ss * x, size * ss * y) for x, y in ((.24, .52), (.42, .70), (.77, .32))],
                  fill=mark, width=max(ss, round(size * ss * .12)), joint="curve")
    return ImageTk.PhotoImage(image.resize((size + gap, size), Image.LANCZOS), master=root)


def apply_theme(root):
    global SCALE
    SCALE = root.winfo_fpixels("1i") / 96
    # JhengHei UI ships with Windows and is hinted for small screen text; Segoe UI has no CJK glyphs.
    family = "Microsoft JhengHei UI" if "Microsoft JhengHei UI" in font.families(root) else None
    for name in ('TkDefaultFont', 'TkTextFont', 'TkMenuFont', 'TkHeadingFont'):
        named = font.nametofont(name, root=root)
        named.configure(size=10, **({"family": family} if family else {}))
    # DESIGN.md colors: surface, canvas, surface-soft; charcoal, slate, hairline, hairline-strong; primary.
    background, surface, subtle = "#f6f5f4", "#ffffff", "#fafaf9"
    ink, muted, border, strong_border = "#37352f", "#5d5b54", "#e5e3df", "#c8c4be"
    accent, accent_hover, accent_pressed = "#5645d4", "#4534b3", "#3a2a99"
    hover, pressed, selected, disabled_bg, disabled_fg = "#efeeec", "#e8e6e2", "#e6e0f5", "#f0eeec", "#a4a097"
    accent_disabled = "#e5e3df"
    heading = (font.nametofont("TkDefaultFont", root=root).cget("family"), 10, "bold")
    root.configure(background=background)
    root.option_add("*Toplevel.background", background)
    for option, value in (("background", surface), ("foreground", ink), ("selectBackground", selected),
                          ("selectForeground", ink), ("relief", "flat"), ("highlightThickness", 1),
                          ("highlightBackground", border), ("highlightColor", accent)):
        root.option_add("*Text." + option, value)
    for option, value in (("background", surface), ("foreground", ink), ("activeBackground", selected),
                          ("activeForeground", ink), ("relief", "flat"), ("borderWidth", 0)):
        root.option_add("*Menu." + option, value)
    style = ttk.Style(root)
    # clam draws every border and color itself, so it is fast and looks the same on all Windows themes.
    style.theme_use("clam")
    style.configure(".", background=background, foreground=ink, font="TkDefaultFont",
                    bordercolor=border, lightcolor=background, darkcolor=background,
                    troughcolor=background, focuscolor=accent, selectbackground=selected, selectforeground=ink)
    style.map(".", foreground=[("disabled", disabled_fg)])
    style.configure("TLabel", padding=0)
    style.configure("Muted.TLabel", foreground=muted)
    style.configure("TLabelframe", background=background, bordercolor=border, lightcolor=background,
                    darkcolor=background, borderwidth=1, relief="solid")
    style.configure("TLabelframe.Label", font=heading, foreground=ink, background=background)

    style.configure("TButton", padding=px(14, 5), background=surface, foreground=ink, bordercolor=strong_border,
                    lightcolor=surface, darkcolor=surface, relief="raised", borderwidth=1, focusthickness=0,
                    anchor="center")
    style.map("TButton",
              background=[("disabled", disabled_bg), ("pressed", pressed), ("active", hover)],
              foreground=[("disabled", disabled_fg)],
              bordercolor=[("disabled", border), ("focus", accent)],
              lightcolor=[("disabled", disabled_bg), ("pressed", pressed), ("active", hover)],
              darkcolor=[("disabled", disabled_bg), ("pressed", pressed), ("active", hover)])
    style.configure("Accent.TButton", background=accent, foreground=surface, bordercolor=accent,
                    lightcolor=accent, darkcolor=accent)
    style.map("Accent.TButton",
              background=[("disabled", accent_disabled), ("pressed", accent_pressed), ("active", accent_hover)],
              foreground=[("disabled", "#bbb8b1"), ("!disabled", surface)],
              bordercolor=[("disabled", accent_disabled), ("pressed", accent_pressed), ("active", accent_hover)],
              lightcolor=[("disabled", accent_disabled), ("pressed", accent_pressed), ("active", accent_hover)],
              darkcolor=[("disabled", accent_disabled), ("pressed", accent_pressed), ("active", accent_hover)])
    style.configure("TMenubutton", padding=px(8, 3), width=0, background=background, bordercolor=background,
                    lightcolor=background, darkcolor=background, arrowcolor=muted, relief="flat")
    style.map("TMenubutton", background=[("disabled", background), ("pressed", pressed), ("active", pressed)],
              bordercolor=[("active", pressed)], lightcolor=[("active", pressed)],
              darkcolor=[("active", pressed)], arrowcolor=[("disabled", disabled_fg)])

    for name in ("TEntry", "TCombobox", "TSpinbox"):
        style.configure(name, padding=px(6, 3), fieldbackground=surface, bordercolor=strong_border,
                        lightcolor=surface, darkcolor=surface, insertcolor=ink, arrowcolor=muted)
        style.map(name, bordercolor=[("focus", accent)], darkcolor=[("focus", accent)],
                  fieldbackground=[("disabled", disabled_bg), ("readonly", surface)])
    # clam marks a checked box with a cross on Tk 8.6, so the indicator uses drawn check-mark images instead.
    if "Check.indicator" not in style.element_names():  # Elements live per interpreter; a second window reuses it.
        boxes = {name: checkbox_image(root, fill, edge, mark) for name, (fill, edge, mark) in {
            "off": (surface, "#a4a097", None), "hover": (hover, "#787671", None),
            "on": (accent, accent, surface), "on_hover": (accent_hover, accent_hover, surface),
            "off_disabled": (disabled_bg, border, None), "on_disabled": (strong_border, strong_border, surface)}.items()}
        root.nametowidget(".")._checkbox_images = boxes  # Tk keeps only a name; Python must hold the images.
        style.element_create("Check.indicator", "image", boxes["off"],
                             ("disabled", "selected", boxes["on_disabled"]), ("disabled", boxes["off_disabled"]),
                             ("selected", "active", boxes["on_hover"]), ("selected", boxes["on"]),
                             ("active", boxes["hover"]), sticky="")
    style.layout("TCheckbutton", [("Checkbutton.padding", {"sticky": "nswe", "children": [
        ("Check.indicator", {"side": "left", "sticky": ""}),
        ("Checkbutton.focus", {"side": "left", "sticky": "w", "children": [
            ("Checkbutton.label", {"sticky": "nswe"})]})]})])
    style.configure("TCheckbutton", padding=px(2, 2))
    style.map("TCheckbutton", background=[("active", background)])
    style.configure("TRadiobutton", indicatorsize=px(14), indicatorbackground=surface, indicatorforeground=accent,
                    upperbordercolor="#a4a097", lowerbordercolor="#a4a097")
    style.map("TRadiobutton", upperbordercolor=[("selected", accent)], lowerbordercolor=[("selected", accent)],
              background=[("active", background)])

    style.configure("TNotebook", background=background, bordercolor=border, lightcolor=subtle,
                    darkcolor=subtle, tabmargins=px(0, 4, 0, 0))
    style.configure("TNotebook.Tab", padding=px(16, 5), background=background, foreground=muted,
                    bordercolor=background, lightcolor=background, darkcolor=background)
    style.map("TNotebook.Tab",
              background=[("selected", subtle), ("active", pressed)],
              foreground=[("selected", ink), ("active", ink)],
              bordercolor=[("selected", border)], lightcolor=[("selected", accent)],
              expand=[("selected", (0, 0, 0, 0))])

    style.configure("Treeview", background=surface, fieldbackground=surface, foreground=ink,
                    bordercolor=border, lightcolor=surface, darkcolor=surface, borderwidth=1,
                    rowheight=font.nametofont("TkDefaultFont", root=root).metrics("linespace") + px(8))
    style.map("Treeview", background=[("selected", selected)], foreground=[("selected", ink)])
    style.configure("Treeview.Heading", font=heading, padding=px(6, 4), background=subtle, foreground=muted,
                    bordercolor=border, lightcolor=subtle, darkcolor=subtle, relief="flat")
    style.map("Treeview.Heading", background=[("active", hover)], foreground=[("active", ink)])
    style.configure("Treeitem.indicator", foreground=muted)

    for orient in ("Vertical", "Horizontal"):
        style.configure(f"{orient}.TScrollbar", background="#d4d1cb", troughcolor=subtle,
                        bordercolor=subtle, lightcolor="#d4d1cb", darkcolor="#d4d1cb",
                        arrowcolor=muted, gripcount=0, relief="flat", arrowsize=px(12))
        style.map(f"{orient}.TScrollbar", background=[("active", "#a4a097")],
                  lightcolor=[("active", "#a4a097")], darkcolor=[("active", "#a4a097")])
    style.configure("TProgressbar", background=accent, troughcolor="#ede9e4", bordercolor="#ede9e4",
                    lightcolor=accent, darkcolor=accent, thickness=px(6))
    style.configure("Sash", sashthickness=px(6), gripcount=0, background=background)
