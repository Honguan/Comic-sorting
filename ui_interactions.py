"""Selection details and keyboard actions scoped to the focused widget."""
from tkinter import Canvas, StringVar, Text, Toplevel, ttk
from ui_theme import px


def details_text(parent, variable, **grid):
    """Read-only details box gridded with `grid`; hidden while empty so tables keep the space."""
    frame = ttk.Frame(parent)
    frame.grid(**grid)
    text = Text(frame, width=1, height=2, wrap='word', font='TkDefaultFont',
                relief='flat', borderwidth=0, padx=px(4), pady=px(4), state='disabled', takefocus=True)
    scrollbar = ttk.Scrollbar(frame, command=text.yview)
    text.configure(yscrollcommand=scrollbar.set)
    text.pack(side='left', fill='both', expand=True)
    scrollbar.pack(side='right', fill='y')
    def refresh(*_args):
        value = variable.get()
        if value:
            frame.grid()
        else:
            frame.grid_remove()
        if text.get('1.0', 'end-1c') != value:
            text.configure(state='normal')
            text.delete('1.0', 'end')
            text.insert('1.0', value)
            text.configure(state='disabled')
            text.yview_moveto(0)
    def select_all(_event):
        text.tag_add('sel', '1.0', 'end-1c')
        return 'break'
    text.bind('<Control-a>', select_all)
    variable.trace_add('write', refresh)
    refresh()
    return frame, text


def show_text(parent, title, content):
    """Open a resizable window with read-only text and a copy button; does not block the caller."""
    window = Toplevel(parent)
    window.title(title)
    window.geometry(f"{px(720)}x{px(420)}")
    window.rowconfigure(0, weight=1)
    window.columnconfigure(0, weight=1)
    window.content = StringVar(window, content)
    _frame, text = details_text(window, window.content, row=0, column=0, sticky='nsew', padx=px(8), pady=px(8))
    def copy():
        window.clipboard_clear()
        window.clipboard_append(content)
    buttons = ttk.Frame(window, padding=px(8, 0, 8, 8))
    buttons.grid(row=1, column=0, sticky='ew')
    ttk.Button(buttons, text="關閉", command=window.destroy).pack(side='right')
    window.copy_button = ttk.Button(buttons, text="複製全部", command=copy)
    window.copy_button.pack(side='right', padx=px(6))
    window.bind('<Escape>', lambda _event: window.destroy())
    text.focus_set()
    return window


def wrap_to_width(label):
    """Re-wrap a label to the width it is given, so long help text never runs past its box."""
    label.bind('<Configure>', lambda event: label.configure(wraplength=event.width) if event.width > 100 else None, add='+')
    return label


def scroll_frame(parent):
    """A frame inside `parent` that scrolls vertically; returns (canvas, frame)."""
    background = ttk.Style(parent).lookup('TFrame', 'background')
    canvas = Canvas(parent, highlightthickness=0, borderwidth=0, background=background)
    scrollbar = ttk.Scrollbar(parent, command=canvas.yview)
    frame = ttk.Frame(canvas)
    window = canvas.create_window(0, 0, window=frame, anchor='nw')
    def overflow(first, last):
        if float(first) <= 0 and float(last) >= 1:
            scrollbar.pack_forget()
        elif not scrollbar.winfo_ismapped():
            scrollbar.pack(side='right', fill='y', before=canvas)
        scrollbar.set(first, last)
    canvas.configure(yscrollcommand=overflow)
    canvas.pack(side='left', fill='both', expand=True)
    frame.bind('<Configure>', lambda _event: canvas.configure(scrollregion=canvas.bbox('all')))
    canvas.bind('<Configure>', lambda event: canvas.itemconfigure(window, width=event.width))
    def wheel(event):
        # Only for widgets on this page; spinboxes keep the wheel for their own value.
        widget = event.widget
        inside = widget is canvas or (not isinstance(widget, str) and str(widget).startswith(str(canvas) + '.'))
        if inside and widget.winfo_class() != 'TSpinbox' and canvas.yview() != (0.0, 1.0):
            canvas.yview_scroll(-1 if event.delta > 0 else 1, 'units')
    canvas.bind_all('<MouseWheel>', wheel, add='+')
    return canvas, frame


class LibraryTree(ttk.Treeview):
    """Materialize chapter rows when expanded or requested by existing callers."""
    def __init__(self, parent, load_children, **options):
        super().__init__(parent, **options)
        self.load_children = load_children
        self.bind('<<TreeviewOpen>>', lambda _event: load_children(self.focus()))

    def get_children(self, item=None):
        if item:
            self.load_children(item)
        return super().get_children(item)

    def item(self, item, option=None, **options):
        if options.get('open'):
            self.load_children(item)
        return super().item(item, option, **options)


def copy_manga_names(tree, series_paths):
    names = list(dict.fromkeys(path.name for path in series_paths))
    if names:
        tree.clipboard_clear()
        tree.clipboard_append("\n".join(names))


def bind_table_shortcuts(tree, selected_paths):
    def select_all(_event=None):
        tree.selection_set(tree.get_children())
        return "break"

    def clear_selection(_event=None):
        tree.selection_remove(tree.selection())
        return "break"

    def copy_paths(_event=None):
        paths = list(dict.fromkeys(str(path) for path in selected_paths()))
        if paths:
            tree.clipboard_clear()
            tree.clipboard_append("\n".join(paths))
        return "break"

    tree.bind("<Control-a>", select_all)
    tree.bind("<Escape>", clear_selection)
    tree.bind("<Control-c>", copy_paths)
    return copy_paths


def bind_search_shortcuts(entry, variable, apply_filter, tree):
    def focus_search(_event=None):
        entry.focus_set()
        entry.selection_range(0, 'end')
        return 'break'

    def search(_event=None):
        apply_filter()
        tree.focus_set()
        return 'break'

    def clear_search(_event=None):
        if variable.get():
            variable.set('')
            apply_filter()
        tree.focus_set()
        return 'break'

    for widget in (entry, tree):
        widget.bind('<Control-f>', focus_search)
    entry.bind('<Return>', search)
    entry.bind('<Escape>', clear_search)
    return focus_search
