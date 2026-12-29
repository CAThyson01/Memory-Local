"""Windows Per-Monitor V2 HiDPI awareness and crisp Windows 11 card UI primitives for Memory."""
from __future__ import annotations

import os
from pathlib import Path
import sys


def hide_console_window() -> bool:
    """Hide an auto-created Windows console window owned solely by this GUI process.

    Never touches an interactive CMD/PowerShell/Windows Terminal shared with a parent shell.
    """
    if os.name != "nt" or not getattr(sys, "frozen", False):
        return False
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.windll.kernel32
        hwnd = k32.GetConsoleWindow()
        if not hwnd:
            return False
        pids = (wintypes.DWORD * 4)()
        count = k32.GetConsoleProcessList(pids, 4)
        if count == 1:
            ctypes.windll.user32.ShowWindow(hwnd, 0)  # SW_HIDE
            return True
    except Exception:
        pass
    return False


def enable_hidpi() -> None:
    """Enable native Windows Per-Monitor V2 DPI awareness before creating Tk()."""
    if os.name != "nt":
        return
    try:
        import ctypes
        if ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return
    except Exception:
        pass
    try:
        import ctypes
        if ctypes.windll.shcore.SetProcessDpiAwareness(2) == 0:
            return
    except Exception:
        pass
    try:
        import ctypes
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


def detect_dpi(win) -> int:
    """Query live monitor DPI (96 = 100%, 144 = 150%, 192 = 200%)."""
    if os.name == "nt":
        try:
            import ctypes
            win.update_idletasks()
            dpi = ctypes.windll.user32.GetDpiForWindow(win.winfo_id())
            if isinstance(dpi, int) and 72 <= dpi <= 480:
                return dpi
        except Exception:
            pass
        try:
            import ctypes
            dpi = ctypes.windll.user32.GetDpiForSystem()
            if isinstance(dpi, int) and 72 <= dpi <= 480:
                return dpi
        except Exception:
            pass
    try:
        return max(72, min(480, int(round(win.winfo_fpixels("1i")))))
    except Exception:
        return 96


def find_icon_assets(root: Path | None = None) -> tuple[Path | None, Path | None]:
    """Locate multi-DPI .ico and high-res PNG icon assets."""
    meipass = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[2]))
    source_root = Path(__file__).resolve().parents[2]
    roots = [r for r in (root, meipass, source_root) if r is not None]
    ico_candidates, png_candidates = [], []
    for base in roots:
        ico_candidates.extend([
            base / "app/_internal/tools/web_archive/memory.ico",
            base / "app/tools/web_archive/memory.ico",
            base / "tools/web_archive/memory.ico",
        ])
        png_candidates.extend([
            base / "app/_internal/tools/web_archive/extension/icons/icon128.png",
            base / "app/tools/web_archive/extension/icons/icon128.png",
            base / "tools/web_archive/extension/icons/icon128.png",
        ])
    return (
        next((p for p in ico_candidates if p.is_file()), None),
        next((p for p in png_candidates if p.is_file()), None),
    )


def find_header_png(dpi: int, root: Path | None = None) -> Path | None:
    """Pick the exact native PNG size (~36pt logical) for crisp header rendering."""
    want = "icon128.png" if dpi >= 192 else "icon48.png" if dpi >= 120 else "icon32.png"
    meipass = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[2]))
    source_root = Path(__file__).resolve().parents[2]
    for base in [r for r in (root, meipass, source_root) if r is not None]:
        for rel in (
            f"app/_internal/tools/web_archive/extension/icons/{want}",
            f"app/tools/web_archive/extension/icons/{want}",
            f"tools/web_archive/extension/icons/{want}",
        ):
            p = base / rel
            if p.is_file():
                return p
    return None


BG = "#F4F6FA"
CARD = "#FFFFFF"
BORDER = "#DCE2EE"
DIVIDER = "#ECEFF6"
INK = "#141926"
MUTED = "#5C667A"
ACCENT = "#2356D8"
ACCENT_HOVER = "#1A44B5"
BTN_BG = "#FFFFFF"
BTN_HOVER = "#EEF3FC"
BTN_BORDER = "#CFD7E6"
TAB_TRACK = "#E7ECF5"
OK = "#156E3D"
WARN_BG = "#FFF8EB"
WARN_BORDER = "#EBC474"
WARN_INK = "#6E4300"


def apply_style(win, *, title: str, root: Path | None = None, chinese: bool | None = None) -> dict:
    """Configure native HiDPI scaling, sharp icons, and flat borderless inner styles."""
    import tkinter as tk
    from tkinter import ttk

    dpi = detect_dpi(win)
    scale = max(1.0, min(2.5, dpi / 96.0))
    try:
        win.tk.call("tk", "scaling", dpi / 72.0)
    except tk.TclError:
        pass
    win.title(title)
    win.configure(bg=BG)

    ico, png128 = find_icon_assets(root)
    ico_applied = False
    if ico:
        try:
            win.iconbitmap(default=str(ico))
            ico_applied = True
        except tk.TclError:
            pass
    # On Windows, memory.ico carries native 16..256 multi-DPI frames; avoid overwriting it
    # with a single downscaled 128px Tk bitmap unless iconbitmap was unavailable.
    if png128 and (os.name != "nt" or not ico_applied):
        try:
            photo = tk.PhotoImage(file=str(png128))
            win.iconphoto(True, photo)
            win._memory_icon_photo = photo
        except tk.TclError:
            pass

    if os.name == "nt":
        font_family = "Segoe UI" if chinese is False else "Microsoft YaHei UI"
    else:
        font_family = "Helvetica"
    style = ttk.Style(win)
    # Use native Windows 'vista' theme for crisp Windows 11 checkboxes, entries & comboboxes
    for theme in ("vista", "xpnative", "clam"):
        if theme in style.theme_names():
            try:
                style.theme_use(theme)
                break
            except tk.TclError:
                continue

    # All inner ttk frames are strictly flat & borderless (outer tk.Frame draws the single 1px card border)
    style.configure(".", font=(font_family, 10), background=BG, foreground=INK)
    style.configure("TFrame", background=BG, relief="flat", borderwidth=0)
    style.configure("Card.TFrame", background=CARD, relief="flat", borderwidth=0)
    style.configure("Banner.TFrame", background=WARN_BG, relief="flat", borderwidth=0)

    style.configure("TLabel", background=BG, foreground=INK, font=(font_family, 10))
    style.configure("Card.TLabel", background=CARD, foreground=INK, font=(font_family, 10))
    style.configure("CardBold.TLabel", background=CARD, foreground=INK, font=(font_family, 10, "bold"))
    style.configure("Muted.TLabel", background=BG, foreground=MUTED, font=(font_family, 9))
    style.configure("CardMuted.TLabel", background=CARD, foreground=MUTED, font=(font_family, 9))
    style.configure("Title.TLabel", background=BG, foreground=INK, font=(font_family, 15, "bold"))
    style.configure("Section.TLabel", background=CARD, foreground=INK, font=(font_family, 10, "bold"))
    style.configure("StatNum.TLabel", background=CARD, foreground=INK, font=(font_family, 14, "bold"))
    style.configure("StatLbl.TLabel", background=CARD, foreground=MUTED, font=(font_family, 9))
    style.configure("Banner.TLabel", background=WARN_BG, foreground=WARN_INK, font=(font_family, 9))
    style.configure("BannerBold.TLabel", background=WARN_BG, foreground=WARN_INK, font=(font_family, 10, "bold"))
    style.configure("StatusOk.TLabel", background=BG, foreground=OK, font=(font_family, 9))

    style.configure("TCheckbutton", background=BG, foreground=INK, font=(font_family, 10))
    style.configure("Card.TCheckbutton", background=CARD, foreground=INK, font=(font_family, 10))
    style.map("Card.TCheckbutton", background=[("active", CARD)], foreground=[("disabled", "#949DAE")])
    style.configure("CardBold.TCheckbutton", background=CARD, foreground=INK, font=(font_family, 10, "bold"))
    style.map("CardBold.TCheckbutton", background=[("active", CARD)], foreground=[("disabled", "#949DAE")])

    style.configure("TEntry", padding=(int(round(6 * scale)), int(round(5 * scale))))
    style.configure("TCombobox", padding=(int(round(6 * scale)), int(round(4 * scale))))

    return {
        "dpi": dpi,
        "scale": scale,
        "font": font_family,
        "px": lambda n: max(1, int(round(n * scale))),
        "wrap": lambda n: max(200, int(round(n * scale))),
    }


def make_card(parent, pad: int):
    """Single clean hairline-bordered pure white card (never doubles borders)."""
    import tkinter as tk
    from tkinter import ttk
    outer = tk.Frame(parent, bg=BORDER, bd=0, highlightthickness=0)
    inner = ttk.Frame(outer, style="Card.TFrame", padding=pad)
    inner.pack(fill="both", expand=True, padx=1, pady=1)
    return outer, inner


def make_button(parent, text: str, command, ui_ctx: dict, *, primary: bool = False, small: bool = False, width: int | None = None):
    """Crisp flat modern Windows 11-style button with clean hover state and zero ugly bevels."""
    import tkinter as tk
    px = ui_ctx["px"]
    font = (ui_ctx["font"], 9 if small else 10, "bold" if primary else "normal")
    bg = ACCENT if primary else BTN_BG
    fg = "#FFFFFF" if primary else INK
    hover = ACCENT_HOVER if primary else BTN_HOVER
    border = ACCENT if primary else BTN_BORDER

    wrap_frame = tk.Frame(parent, bg=border, bd=0, highlightthickness=0)
    btn = tk.Button(
        wrap_frame,
        text=text,
        command=command,
        font=font,
        bg=bg,
        fg=fg,
        activebackground=hover,
        activeforeground=fg,
        disabledforeground="#B7C4E8" if primary else "#9CA5B4",
        relief="flat",
        bd=0,
        highlightthickness=0,
        cursor="hand2",
        padx=px(12 if small else 16),
        pady=px(5 if small else 7),
        **({"width": width} if width is not None else {}),
    )
    btn.pack(fill="both", expand=True, padx=0 if primary else 1, pady=0 if primary else 1)

    def on_enter(_e):
        if str(btn["state"]) != "disabled":
            btn.configure(bg=hover)

    def on_leave(_e):
        if str(btn["state"]) != "disabled":
            btn.configure(bg=bg)

    btn.bind("<Enter>", on_enter)
    btn.bind("<Leave>", on_leave)
    wrap_frame.button = btn
    return wrap_frame


def make_divider(parent, pady: int = 8):
    """Subtle 1px horizontal divider inside a card."""
    import tkinter as tk
    line = tk.Frame(parent, bg=DIVIDER, height=1, bd=0, highlightthickness=0)
    line.pack(fill="x", pady=pady)
    return line


def make_action_row(parent, title: str, desc: str, btn_text: str, command, ui_ctx: dict, *, primary: bool = False, divider: bool = True, desc_width: int = 475):
    """Spacious self-explanatory setting/action row: title + 1-line explanation on left, crisp aligned button on right."""
    from tkinter import ttk
    px = ui_ctx["px"]
    wrap = ui_ctx["wrap"]
    if divider:
        make_divider(parent, pady=px(6))
    row = ttk.Frame(parent, style="Card.TFrame")
    row.pack(fill="x", pady=px(1))
    text_col = ttk.Frame(row, style="Card.TFrame")
    text_col.pack(side="left", fill="x", expand=True, padx=(0, px(16)))
    ttk.Label(text_col, text=title, style="CardBold.TLabel").pack(anchor="w")
    ttk.Label(text_col, text=desc, style="CardMuted.TLabel", wraplength=wrap(desc_width)).pack(anchor="w", pady=(px(2), 0))
    btn_wrap = make_button(row, btn_text, command, ui_ctx, primary=primary, small=True, width=12)
    btn_wrap.pack(side="right", anchor="center")
    return btn_wrap


def make_toggle_row(parent, title: str, desc: str, variable, command, ui_ctx: dict, *, divider: bool = True, desc_width: int = 560):
    """Clean vertical toggle row with native checkbox + bold title + muted 1-line description below."""
    from tkinter import ttk
    px = ui_ctx["px"]
    wrap = ui_ctx["wrap"]
    if divider:
        make_divider(parent, pady=px(6))
    block = ttk.Frame(parent, style="Card.TFrame")
    block.pack(fill="x", pady=px(1))
    cb = ttk.Checkbutton(block, text=title, variable=variable, style="CardBold.TCheckbutton", command=command)
    cb.pack(anchor="w")
    ttk.Label(block, text=desc, style="CardMuted.TLabel", wraplength=wrap(desc_width)).pack(
        anchor="w", padx=(px(22), 0), pady=(px(1), 0),
    )
    return cb


def make_tab_bar(parent, tabs: list[tuple[str, str]], on_select, ui_ctx: dict):
    """Modern segmented pill tab switcher with crisp active highlight."""
    import tkinter as tk
    px = ui_ctx["px"]
    track = tk.Frame(parent, bg=TAB_TRACK, bd=0, highlightthickness=0)
    track.pack(fill="x", pady=(0, px(12)))
    inner = tk.Frame(track, bg=TAB_TRACK, bd=0)
    inner.pack(fill="x", padx=px(4), pady=px(4))

    buttons: dict[str, tk.Button] = {}

    def select(key: str):
        for k, btn in buttons.items():
            active = k == key
            btn.configure(
                bg=CARD if active else TAB_TRACK,
                fg=ACCENT if active else MUTED,
                font=(ui_ctx["font"], 10, "bold" if active else "normal"),
            )
        on_select(key)

    for idx, (key, label) in enumerate(tabs):
        inner.columnconfigure(idx, weight=1)
        b = tk.Button(
            inner,
            text=label,
            command=lambda k=key: select(k),
            relief="flat",
            bd=0,
            highlightthickness=0,
            cursor="hand2",
            bg=TAB_TRACK,
            fg=MUTED,
            activebackground=CARD,
            activeforeground=ACCENT,
            font=(ui_ctx["font"], 10),
            pady=px(7),
        )
        b.grid(row=0, column=idx, sticky="ew", padx=px(2))
        buttons[key] = b

    return track, select


def add_header(parent, title: str, subtitle: str, ui_ctx: dict, root: Path | None = None, right_widget_factory=None):
    """Render a crisp top header with high-resolution Memory icon and optional right-side controls."""
    import tkinter as tk
    from tkinter import ttk
    px = ui_ctx["px"]
    wrap = ui_ctx["wrap"]
    row = ttk.Frame(parent)
    row.pack(fill="x", pady=(0, px(14)))
    png = find_header_png(ui_ctx["dpi"], root)
    if png:
        try:
            img = tk.PhotoImage(file=str(png))
            if png.name == "icon128.png":
                img = img.subsample(2, 2)
            lbl = ttk.Label(row, image=img)
            lbl.image = img
            lbl.pack(side="left", padx=(0, px(12)))
        except tk.TclError:
            pass
    text_col = ttk.Frame(row)
    text_col.pack(side="left", fill="x", expand=True)
    ttk.Label(text_col, text=title, style="Title.TLabel").pack(anchor="w")
    if subtitle:
        ttk.Label(text_col, text=subtitle, style="Muted.TLabel", wraplength=wrap(420)).pack(anchor="w", pady=(px(2), 0))
    if right_widget_factory is not None:
        right = ttk.Frame(row)
        right.pack(side="right", anchor="center")
        right_widget_factory(right)
    return row


def center_and_lift(win, min_w: int = 0) -> None:
    """Size cleanly within screen bounds, center on display, and raise to front."""
    import tkinter as tk
    win.update_idletasks()
    w = max(win.winfo_reqwidth(), min_w)
    h = win.winfo_reqheight()
    sw = win.winfo_screenwidth()
    sh = win.winfo_screenheight()
    w = min(w, max(480, sw - 60))
    h = min(h, max(400, sh - 80))
    x = max(0, (sw - w) // 2)
    y = max(0, (sh - h) // 3)
    win.geometry(f"{w}x{h}+{x}+{y}")
    win.deiconify()
    try:
        win.lift()
        win.focus_force()
    except tk.TclError:
        pass
