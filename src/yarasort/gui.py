"""Accessible desktop interface for YaraSort (Tkinter; no extra pip dependency)."""
from __future__ import annotations

import argparse
import heapq
import json
import os
import queue
import sys
import tempfile
import threading
import weakref
from collections import OrderedDict, defaultdict
from pathlib import Path
from typing import Callable, Optional

try:  # Keep the CLI usable on minimal/headless systems without Tk installed.
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
    import tkinter.font as tkfont
except ImportError:  # pragma: no cover - depends on the host OS packaging
    tk = None  # type: ignore[assignment]
    filedialog = messagebox = ttk = tkfont = None  # type: ignore[assignment]

from .classify import Classifier, bundled_rules_path
from .config import DEFAULT_CONFIG_TOML, Config, find_config, load_config
from .journal import Journal, list_runs, undo_run
from .planner import (
    apply_moves,
    check_safe_target,
    find_duplicate_groups,
    iter_candidates,
    plan_moves,
)


GUI_THEMES = ("Light", "Dark")
GUI_TEXT_SIZES = ("100%", "115%", "130%", "150%", "175%")
SHAPE_CACHE_MAX_ITEMS = 48
SHAPE_CACHE_MAX_BYTES = 12 * 1024 * 1024
FOLDER_PICKER_MAX_ROWS = 2000


def gui_preferences_path() -> Path:
    """Return the XDG-compliant path for non-sensitive desktop preferences."""
    config_home = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")).expanduser()
    return config_home / "yarasort" / "gui.json"


def load_gui_preferences() -> dict:
    """Load validated appearance preferences; tolerate missing/corrupt files."""
    defaults = {"theme": "Light", "text_size": "100%"}
    try:
        data = json.loads(gui_preferences_path().read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return defaults
    if not isinstance(data, dict):
        return defaults
    theme = data.get("theme")
    text_size = data.get("text_size")
    return {
        "theme": theme if theme in GUI_THEMES else defaults["theme"],
        "text_size": text_size if text_size in GUI_TEXT_SIZES else defaults["text_size"],
    }


def save_gui_preferences(theme: str, text_size: str) -> None:
    """Atomically store appearance choices without saving paths or file data."""
    if theme not in GUI_THEMES or text_size not in GUI_TEXT_SIZES:
        return
    target = gui_preferences_path()
    temporary = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        # mkstemp creates a unique owner-only file in the same directory, so
        # concurrent app instances cannot collide on a predictable temp name.
        fd, temporary_name = tempfile.mkstemp(prefix=".gui.json.", suffix=".tmp", dir=target.parent)
        temporary = Path(temporary_name)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"theme": theme, "text_size": text_size}, handle)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, target)
    except OSError:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


if tk is not None:
    def _png_chunk(kind: bytes, data: bytes) -> bytes:
        import struct
        import zlib
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)


    def _rounded_rect_png(width: int, height: int, fill: str, outline: str, radius: int = 12, outline_only: bool = False) -> bytes:
        """Render a small anti-aliased rounded rectangle efficiently.

        Most pixels in a rounded rectangle are plain fill or a straight one-pixel
        edge. Supersampling is therefore restricted to the four corner regions;
        the previous implementation tested 16 samples for every pixel and made
        window resizing block the Tk event loop on low-end computers.
        """
        import struct
        import zlib

        width = max(2, int(width))
        height = max(2, int(height))
        scale = 4
        radius = max(1, min(int(radius), width // 2, height // 2))
        border_rgb = tuple(int(outline.lstrip("#")[i:i + 2], 16) for i in (0, 2, 4))
        fill_rgb = tuple(int(fill.lstrip("#")[i:i + 2], 16) for i in (0, 2, 4))
        fill_px = bytes((*fill_rgb, 255))
        border_px = bytes((*border_rgb, 255))
        transparent_px = b"\x00\x00\x00\x00"
        inner_radius = max(0, radius - 1)

        def inside_round_rect(px: float, py: float, left: float, top: float,
                              right: float, bottom: float, r: float) -> bool:
            cx = min(max(px, left + r), right - r)
            cy = min(max(py, top + r), bottom - r)
            dx, dy = px - cx, py - cy
            return dx * dx + dy * dy <= r * r

        def corner_pixel(x: int, y: int) -> bytes:
            border_count = 0
            fill_count = 0
            for sy in range(scale):
                py = y + (sy + 0.5) / scale
                for sx in range(scale):
                    px = x + (sx + 0.5) / scale
                    if inside_round_rect(px, py, 0, 0, width, height, radius):
                        in_inner = (
                            not outline_only and width > 2 and height > 2 and
                            inside_round_rect(px, py, 1, 1, width - 1, height - 1, inner_radius)
                        )
                        if in_inner:
                            fill_count += 1
                        else:
                            border_count += 1
            covered = border_count + fill_count
            if not covered:
                return transparent_px
            alpha = round(255 * covered / (scale * scale))
            red = round((border_rgb[0] * border_count + fill_rgb[0] * fill_count) / covered)
            green = round((border_rgb[1] * border_count + fill_rgb[1] * fill_count) / covered)
            blue = round((border_rgb[2] * border_count + fill_rgb[2] * fill_count) / covered)
            return bytes((red, green, blue, alpha))

        raw = bytearray()
        left_xs = range(radius)
        right_xs = range(width - radius, width)
        for y in range(height):
            row = bytearray(fill_px * width)
            if y == 0 or y == height - 1:
                # The straight top/bottom edges between the corner arcs.
                for x in range(radius, width - radius):
                    offset = x * 4
                    row[offset:offset + 4] = border_px
            elif radius <= y < height - radius:
                row[0:4] = border_px
                row[(width - 1) * 4:width * 4] = border_px

            if y < radius:
                for x in left_xs:
                    offset = x * 4
                    row[offset:offset + 4] = corner_pixel(x, y)
                for x in right_xs:
                    offset = x * 4
                    row[offset:offset + 4] = corner_pixel(x, y)
            elif y >= height - radius:
                for x in left_xs:
                    offset = x * 4
                    row[offset:offset + 4] = corner_pixel(x, y)
                for x in right_xs:
                    offset = x * 4
                    row[offset:offset + 4] = corner_pixel(x, y)

            if outline_only:
                # Retain the straight one-pixel border and corner antialiasing.
                if 0 < y < height - 1 and radius < width - radius:
                    row[radius * 4:(width - radius) * 4] = transparent_px * (width - 2 * radius)
            raw.append(0)
            raw.extend(row)

        png = b"\x89PNG\r\n\x1a\n"
        png += _png_chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
        png += _png_chunk(b"IDAT", zlib.compress(bytes(raw), 3))
        png += _png_chunk(b"IEND", b"")
        return png


    class RoundedButton(tk.Canvas):
        """A compact rectangular button with subtly rounded, anti-aliased corners."""

        def __init__(self, parent, app, text, command, variant="secondary", state="normal", stretch=False, width=None):
            self.app = app
            self.text = text
            self.command = command
            self.variant = variant
            self._button_state = state
            self.stretch = stretch
            self._explicit_width = width
            self._surface = app._surface_color(parent)
            self._hover = False
            self._pressed = False
            self._bg_photo = None
            self._draw_after = None
            try:
                measured = tkfont.nametofont("TkDefaultFont").measure(text) + 38
            except Exception:
                measured = 150
            requested_width = width or (max(190, measured) if stretch else max(104, measured))
            super().__init__(
                parent, height=40, width=requested_width, bd=0, highlightthickness=0,
                background=self._surface, takefocus=(state != "disabled"), cursor="hand2"
            )
            self.bind("<Configure>", self._schedule_draw, add="+")
            self.bind("<Enter>", self._on_enter)
            self.bind("<Leave>", self._on_leave)
            self.bind("<ButtonPress-1>", self._on_press)
            self.bind("<ButtonRelease-1>", self._on_release)
            self.bind("<Return>", self._on_key)
            self.bind("<space>", self._on_key)
            self.bind("<FocusIn>", self._schedule_draw)
            self.bind("<FocusOut>", self._schedule_draw)
            self.bind("<Destroy>", self._on_destroy, add="+")
            app._register_custom_control(self)
            self._draw()

        def _on_destroy(self, event=None):
            if event is not None and event.widget is not self:
                return
            if self._draw_after is not None:
                try:
                    self.after_cancel(self._draw_after)
                except tk.TclError:
                    pass
                self._draw_after = None
            self.app._unregister_custom_control(self)

        def set_variant(self, variant):
            self.variant = variant
            self._schedule_draw()

        def set_text(self, text):
            self.text = text
            self._refresh_width()
            self._schedule_draw()

        def _refresh_width(self):
            try:
                measured = tkfont.nametofont("TkDefaultFont").measure(self.text) + 38
            except Exception:
                measured = 150
            requested = max(self._explicit_width or 104, measured)
            if self.stretch:
                requested = max(190, requested)
            super().configure(width=requested)

        def _palette(self):
            c = self.app.colors
            if self._button_state == "disabled":
                return c["disabled_bg"], c["disabled_text"], c["border"]
            if self.variant == "primary":
                fill = c["accent_hover"] if self._hover or self._pressed else c["accent"]
                return fill, "#ffffff", fill
            if self.variant in ("nav", "nav_active"):
                active = self.variant == "nav_active"
                fill = c["selected"] if active or self._hover else c["sidebar"]
                foreground = c["accent"] if active else c["muted"]
                return fill, foreground, fill
            fill = c["selected"] if self._hover or self._pressed else c["panel2"]
            return fill, c["text"], c["border"]

        def _schedule_draw(self, _event=None):
            if not self.winfo_exists():
                return
            # Debounce Configure storms: resizing a window can emit dozens of
            # events per second. Render once after the geometry settles.
            if self._draw_after is not None:
                try:
                    self.after_cancel(self._draw_after)
                except tk.TclError:
                    pass
            try:
                self._draw_after = self.after(65, self._draw)
            except tk.TclError:
                self._draw_after = None

        def _draw(self):
            self._draw_after = None
            if not self.winfo_exists():
                return
            self.delete("all")
            self._surface = self.app._surface_color(self.master)
            super().configure(background=self._surface)
            actual_width = self.winfo_width()
            actual_height = self.winfo_height()
            width = max(48, actual_width if actual_width > 1 else int(float(self.cget("width"))))
            height = max(34, actual_height if actual_height > 1 else int(float(self.cget("height"))))
            fill, foreground, outline = self._palette()
            key = (width, height, fill, outline, 6)
            photo = self.app._shape_photo(key)
            self._bg_photo = photo
            self.create_image(0, 0, anchor="nw", image=photo)
            if self.focus_get() is self:
                # A crisp, inset focus rectangle is deliberately separate from
                # the background artwork so it remains visible to keyboard users.
                self.create_rectangle(2, 2, width - 3, height - 3,
                                      outline=self.app.colors["focus"], width=1)
            font = ("TkDefaultFont", max(9, round(10 * self.app._font_scale)), "bold") if self.variant == "primary" else "TkDefaultFont"
            self.create_text(width / 2, height / 2, text=self.text, fill=foreground, font=font)
            self.configure(cursor="arrow" if self._button_state == "disabled" else "hand2")

        def _on_enter(self, _event):
            self._hover = True
            self._schedule_draw()

        def _on_leave(self, _event):
            self._hover = False
            self._pressed = False
            self._schedule_draw()

        def _on_press(self, _event):
            if self._button_state != "disabled":
                self._pressed = True
                self.focus_set()
                self._schedule_draw()

        def _on_release(self, event):
            was_pressed = self._pressed
            self._pressed = False
            self._schedule_draw()
            if was_pressed and self._button_state != "disabled":
                if 0 <= event.x <= self.winfo_width() and 0 <= event.y <= self.winfo_height():
                    self.invoke()

        def _on_key(self, _event):
            self.invoke()
            return "break"

        def invoke(self):
            if self._button_state != "disabled" and callable(self.command):
                self.command()

        def configure(self, cnf=None, **kwargs):
            if isinstance(cnf, dict):
                kwargs = {**cnf, **kwargs}
                cnf = None
            if "state" in kwargs:
                self._button_state = kwargs.pop("state")
                super().configure(takefocus=(self._button_state != "disabled"))
                self._schedule_draw()
            if "text" in kwargs:
                self.text = kwargs.pop("text")
                self._refresh_width()
                self._schedule_draw()
            if "command" in kwargs:
                self.command = kwargs.pop("command")
            return super().configure(cnf, **kwargs)

        config = configure

        def refresh_appearance(self):
            self._surface = self.app._surface_color(self.master)
            super().configure(background=self._surface)
            self._refresh_width()
            self._schedule_draw()


    class RoundedPanel(tk.Frame):
        """Rounded card with a padded child frame, safe native Tk lifecycle."""

        def __init__(self, parent, app, surface="panel", padding=14, radius=12):
            self.app = app
            self.surface = surface
            self.radius = radius
            self._draw_after = None
            self._photo = None
            padx, pady = (padding, padding) if isinstance(padding, int) else padding
            parent_bg = app._surface_color(parent)
            super().__init__(parent, background=parent_bg, bd=0, highlightthickness=0)
            self._canvas = tk.Canvas(
                self, bd=0, highlightthickness=0, background=parent_bg, takefocus=False,
            )
            self._canvas.place(x=0, y=0, relwidth=1, relheight=1)
            self._canvas.tk.call("lower", self._canvas._w)
            content_style = {
                "panel": "Card.TFrame",
                "info": "Info.TFrame",
                "panel2": "InputSurface.TFrame",
            }.get(surface, "Card.TFrame")
            self.content = ttk.Frame(self, style=content_style)
            # pack padding creates a genuine inset. It keeps child backgrounds
            # away from rounded corners without proxy widgets or overridden
            # geometry/lifecycle methods.
            self.content.pack(fill="both", expand=True, padx=padx, pady=pady)
            self.bind("<Configure>", self._schedule_draw, add="+")
            self._canvas.bind("<Configure>", self._schedule_draw, add="+")
            self.bind("<Destroy>", self._on_destroy, add="+")
            app._register_panel(self)

        def _on_destroy(self, event=None):
            if event is not None and event.widget is not self:
                return
            if self._draw_after is not None:
                try:
                    self.after_cancel(self._draw_after)
                except tk.TclError:
                    pass
                self._draw_after = None

        def _schedule_draw(self, _event=None):
            if not self.winfo_exists():
                return
            # Coalesce size/theme changes so each panel is rasterized once
            # after a resize burst rather than repeatedly during the drag.
            if self._draw_after is not None:
                try:
                    self.after_cancel(self._draw_after)
                except tk.TclError:
                    pass
            try:
                self._draw_after = self.after(85, self._draw)
            except tk.TclError:
                self._draw_after = None

        def _draw(self):
            self._draw_after = None
            try:
                if not self.winfo_exists():
                    return
                width, height = self._canvas.winfo_width(), self._canvas.winfo_height()
                if width < 4 or height < 4:
                    return
                parent_surface = self.app._surface_color(self.master)
                fill = self.app.colors[self.surface]
                self.configure(background=parent_surface)
                self._canvas.configure(background=parent_surface)
                photo = self.app._shape_photo(
                    (width, height, fill, self.app.colors["border"], self.radius)
                )
                self._photo = photo
                self._canvas.delete("all")
                self._canvas.create_image(0, 0, anchor="nw", image=photo)
            except tk.TclError:
                return

        def refresh_appearance(self):
            try:
                parent_surface = self.app._surface_color(self.master)
                self.configure(background=parent_surface)
                self._canvas.configure(background=parent_surface)
                self._schedule_draw()
            except tk.TclError:
                pass


    class PillSelector(tk.Canvas):
        """A small-radius selector with a themed popup list that follows the window."""

        def __init__(self, parent, app, variable, values, on_change, width=112):
            self.app = app
            self.variable = variable
            self.values = tuple(values)
            self.on_change = on_change
            self._hover = False
            self._menu = None
            self._menu_rows = []
            self._active_index = 0
            self._owner_geometry = None
            self._width = width
            self._surface = app._surface_color(parent)
            self._bg_photo = None
            self._draw_after = None
            super().__init__(
                parent, width=width, height=38, bd=0, highlightthickness=0,
                background=self._surface, takefocus=True, cursor="hand2"
            )
            self.bind("<Configure>", self._schedule_draw, add="+")
            self.bind("<Enter>", self._on_enter)
            self.bind("<Leave>", self._on_leave)
            self.bind("<Button-1>", self._popup)
            self.bind("<Return>", self._popup)
            self.bind("<space>", self._popup)
            self.bind("<Down>", self._popup)
            self.bind("<FocusIn>", self._schedule_draw)
            self.bind("<FocusOut>", self._schedule_draw)
            self.bind("<Destroy>", self._on_destroy, add="+")
            app._register_custom_control(self)
            self._draw()

        def _on_destroy(self, event=None):
            if event is not None and event.widget is not self:
                return
            if self._draw_after is not None:
                try:
                    self.after_cancel(self._draw_after)
                except tk.TclError:
                    pass
                self._draw_after = None
            self.close_popup()
            self.app._unregister_custom_control(self)

        def _schedule_draw(self, _event=None):
            if not self.winfo_exists():
                return
            if self._draw_after is not None:
                try:
                    self.after_cancel(self._draw_after)
                except tk.TclError:
                    pass
            try:
                self._draw_after = self.after(65, self._draw)
            except tk.TclError:
                self._draw_after = None

        def _draw(self):
            self._draw_after = None
            if not self.winfo_exists():
                return
            self.delete("all")
            self._surface = self.app._surface_color(self.master)
            super().configure(background=self._surface)
            w = max(self._width, self.winfo_width())
            h = max(34, self.winfo_height())
            c = self.app.colors
            fill = c["selected"] if self._hover else c["panel2"]
            key = (w, h, fill, c["border"], 6)
            photo = self.app._shape_photo(key)
            self._bg_photo = photo
            self.create_image(0, 0, anchor="nw", image=photo)
            font = ("TkDefaultFont", max(9, round(10 * self.app._font_scale)))
            self.create_text(12, h / 2, text=str(self.variable.get()), anchor="w", fill=c["text"], font=font)
            self.create_text(w - 15, h / 2 - 1, text="▾", fill=c["muted"], font=font)
            if self.focus_get() is self:
                self.create_rectangle(2, 2, w - 3, h - 3, outline=c["focus"], width=1)

        def _on_enter(self, _event):
            self._hover = True
            self._schedule_draw()

        def _on_leave(self, _event):
            self._hover = False
            self._schedule_draw()

        def _popup(self, _event=None):
            if self._menu is not None:
                self.close_popup()
                return "break"
            self.app._close_selector_popups()
            self.focus_set()
            c = self.app.colors
            popup = tk.Toplevel(self.app.root)
            popup.withdraw()
            popup.overrideredirect(True)
            popup.transient(self.app.root)
            popup.configure(background=c["bg"])
            popup.bind("<Escape>", lambda _event: self.close_popup())
            popup.bind("<Up>", lambda _event: self._move_active(-1))
            popup.bind("<Down>", lambda _event: self._move_active(1))
            popup.bind("<Return>", lambda _event: self._select_active())
            # Do not dismiss on transient focus changes: several Linux window
            # managers briefly report no focused child for override-redirect
            # popups. Outside clicks and Escape handle dismissal reliably.

            outer = self.app._rounded_panel(popup, padding=4, surface="panel", radius=10)
            outer.pack(fill="both", expand=True)
            panel = tk.Frame(outer.content, background=c["panel"], bd=0, padx=4, pady=4)
            panel.pack(fill="both", expand=True)
            self._menu_rows = []
            current = str(self.variable.get())
            self._active_index = self.values.index(current) if current in self.values else 0
            for index, value in enumerate(self.values):
                row = tk.Frame(panel, background=c["panel"], bd=0, height=34)
                row.pack(fill="x", expand=True)
                row.pack_propagate(False)
                marker = "✓" if value == current else ""
                label = tk.Label(
                    row, text=f"{marker:1}  {value}", anchor="w", padx=10,
                    background=c["panel"], foreground=c["text"],
                    font=("TkDefaultFont", max(9, round(10 * self.app._font_scale))),
                    cursor="hand2", takefocus=False,
                )
                label.pack(fill="both", expand=True)
                for widget in (row, label):
                    widget.bind("<Enter>", lambda _e, i=index: self._set_active(i))
                    widget.bind("<Leave>", lambda _e: self._refresh_menu_rows())
                    widget.bind("<Button-1>", lambda _e, v=value: self._choose(v))
                self._menu_rows.append((row, label, value))
            self._menu = popup
            # Remember the actual application geometry at open time. Tk can
            # deliver delayed Configure events for an unchanged window; those
            # must not dismiss a newly opened selector.
            self._owner_geometry = self.app._window_geometry()
            popup.update_idletasks()
            popup_width = max(self.winfo_width(), 148)
            popup_height = max(38, panel.winfo_reqheight() + 2)
            screen_w = self.winfo_screenwidth()
            screen_h = self.winfo_screenheight()
            x = self.winfo_rootx()
            y = self.winfo_rooty() + self.winfo_height()
            if x + popup_width > screen_w - 8:
                x = max(8, screen_w - popup_width - 8)
            if y + popup_height > screen_h - 8:
                y = max(8, self.winfo_rooty() - popup_height)
            popup.geometry(f"{popup_width}x{popup_height}+{x}+{y}")
            popup.deiconify()
            popup.lift()
            popup.focus_set()
            self._refresh_menu_rows()
            return "break"

        def _on_popup_focus_out(self, _event=None):
            if self._menu is not None:
                try:
                    self.app.root.after_idle(self._dismiss_if_focus_left)
                except tk.TclError:
                    self.close_popup()

        def _dismiss_if_focus_left(self):
            popup = self._menu
            if popup is None:
                return
            try:
                focused = self.app.root.focus_get()
                if focused is None or focused.winfo_toplevel() is not popup:
                    self.close_popup()
            except tk.TclError:
                self.close_popup()

        def _set_active(self, index):
            if not self.values:
                return
            self._active_index = max(0, min(index, len(self.values) - 1))
            self._refresh_menu_rows()

        def _move_active(self, delta):
            self._set_active((self._active_index + delta) % len(self.values))
            return "break"

        def _select_active(self):
            if self.values:
                self._choose(self.values[self._active_index])
            return "break"

        def _refresh_menu_rows(self):
            if self._menu is None:
                return
            selected = str(self.variable.get())
            c = self.app.colors
            for index, (row, label, value) in enumerate(self._menu_rows):
                active = index == self._active_index
                chosen = value == selected
                background = c["selected"] if active or chosen else c["panel"]
                foreground = c["text"]
                marker = "✓" if chosen else " "
                row.configure(background=background)
                label.configure(background=background, foreground=foreground, text=f"{marker}  {value}")

        def _choose(self, value):
            self.close_popup()
            self.variable.set(value)
            self.on_change(value)
            self._schedule_draw()

        def close_popup(self):
            popup, self._menu = self._menu, None
            self._owner_geometry = None
            self._menu_rows = []
            if popup is not None:
                try:
                    popup.destroy()
                except tk.TclError:
                    pass

        def refresh_appearance(self):
            self.close_popup()
            self._surface = self.app._surface_color(self.master)
            super().configure(background=self._surface)
            self._schedule_draw()

else:  # Keep importing the CLI module possible on headless/minimal systems.
    class RoundedButton:  # pragma: no cover
        pass

    class PillSelector:  # pragma: no cover
        pass

    class RoundedPanel:  # pragma: no cover
        pass

class TaskCancelled(Exception):
    """Raised when a cancellable background task is stopped by the user."""


class YaraSortApp:
    """A keyboard-friendly desktop UI around the existing YARA sorting engine."""

    def __init__(self, root, config_path: Optional[Path] = None) -> None:
        self.root = root
        self.config_path = config_path
        try:
            self.cfg: Config = load_config(config_path)
        except Exception as exc:
            messagebox.showerror("YaraSort settings error", str(exc), parent=root)
            root.destroy()
            raise

        self.root.title("YaraSort — File Organizer")
        screen_width = max(320, self.root.winfo_screenwidth())
        screen_height = max(320, self.root.winfo_screenheight())
        # Keep both the requested size and WM minimum inside the usable screen.
        # The former 800x560 minimum could exceed small laptop/netbook displays.
        minimum_width = min(800, screen_width - 16)
        minimum_height = min(560, screen_height - 48)
        window_width = min(screen_width - 16, max(minimum_width, screen_width - 80, 640))
        window_height = min(screen_height - 16, max(minimum_height, screen_height - 90, 440))
        x = max(0, (screen_width - window_width) // 2)
        y = max(0, (screen_height - window_height) // 2)
        self.root.geometry(f"{window_width}x{window_height}+{x}+{y}")
        self.root.minsize(minimum_width, minimum_height)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        preferences = load_gui_preferences()
        self.folder_var = tk.StringVar(value=str(Path.home() / "Downloads"))
        self.recursive_var = tk.BooleanVar(value=self.cfg.recursive)
        self.duplicate_recursive_var = tk.BooleanVar(value=True)
        self.theme_var = tk.StringVar(value=preferences["theme"])
        self.text_size_var = tk.StringVar(value=preferences["text_size"])
        self.status_var = tk.StringVar(value="Ready. Choose a folder to get started.")
        self.task_var = tk.StringVar(value="")
        self.total_files_var = tk.StringVar(value="—")
        self.move_count_var = tk.StringVar(value="—")
        self.issue_count_var = tk.StringVar(value="—")
        self.history_count_var = tk.StringVar(value="—")

        self.current_preview: Optional[dict] = None
        self._events: queue.Queue = queue.Queue()
        self._cancel_event: Optional[threading.Event] = None
        self._busy = False
        self._can_cancel = False
        self._busy_button_states = []
        self._close_after_task = False
        self._active_page = "Dashboard"
        self._page_frames = {}
        self._nav_buttons = {}
        self._font_scale = 1.0
        self._history_dirty = True
        self._history_loading = False
        self._history_run_cache = {}

        self._custom_controls = []
        self._responsive_wrap_labels = []
        self._rounded_panels = weakref.WeakSet()
        self._shape_image_cache = OrderedDict()
        self._shape_image_cache_bytes = 0
        self._classifier_cache_key = None
        self._classifier_cache_value = None
        self._scroll_update_after = None
        self._responsive_after = None
        self._drain_after = None
        self._history_poll_after = None
        self._unmap_after = None
        self._destroying = False
        self._global_bindings = []
        self._responsive_mode = None
        self._tree_population_generation = {}
        self._tree_population_after = {}
        self.style = ttk.Style(root)
        try:
            self.style.theme_use("clam")
        except tk.TclError:
            pass
        self._set_theme(preferences["theme"])
        self._build_shell()
        self._build_pages()
        # A preview is tied to both the selected folder and recursive option.
        # Editing either must invalidate it before the user can apply stale moves.
        self.folder_var.trace_add("write", self._invalidate_preview)
        self.recursive_var.trace_add("write", self._invalidate_preview)
        self._show_page("Dashboard")
        self._refresh_history()

        self.root.bind("<Control-o>", lambda _e: self._browse_folder())
        self.root.bind("<Control-s>", lambda _e: self._scan())
        self.root.bind("<F5>", lambda _e: self._scan())
        self.root.bind("<Alt-1>", lambda _e: self._show_page("Dashboard"))
        self.root.bind("<Alt-2>", lambda _e: self._show_page("Organize"))
        self.root.bind("<Alt-3>", lambda _e: self._show_page("History"))
        self.root.bind("<Alt-4>", lambda _e: self._show_page("Settings"))
        # A selector popup belongs to the window geometry. Close it as soon as
        # the user resizes, moves, minimizes, or otherwise reconfigures the app.
        self.root.bind("<Configure>", self._on_root_configure, add="+")
        self.root.bind("<Unmap>", self._on_root_unmap, add="+")
        self.root.bind("<Map>", self._on_root_map, add="+")
        self.root.bind("<Configure>", self._schedule_responsive_layout, add="+")
        self.root.bind("<Destroy>", self._on_root_destroy, add="+")
        func_id = self.root.bind_all("<Button-1>", self._on_global_click, add="+")
        if func_id:
            self._global_bindings.append(("<Button-1>", func_id))
        self._responsive_after = self.root.after_idle(self._apply_responsive_layout)

    # --------------------------------------------------------------- layout

    def _build_shell(self) -> None:
        self.shell = ttk.Frame(self.root, style="App.TFrame")
        self.shell.pack(fill="both", expand=True)
        self.sidebar = ttk.Frame(self.shell, style="Sidebar.TFrame", width=226)
        self.sidebar.pack(side="left", fill="y")
        self.sidebar.pack_propagate(False)

        brand = ttk.Frame(self.sidebar, style="Sidebar.TFrame", padding=(20, 26, 16, 28))
        brand.pack(fill="x")
        self.brand = brand
        self.brand_label = ttk.Label(brand, text="YaraSort", style="Brand.TLabel")
        self.brand_label.pack(anchor="w")
        self.brand_sub_label = ttk.Label(brand, text="CONTENT-BASED FILE ORGANIZER", style="BrandSub.TLabel")
        self.brand_sub_label.pack(anchor="w", pady=(4, 0))

        nav = ttk.Frame(self.sidebar, style="Sidebar.TFrame", padding=(12, 6, 12, 10))
        nav.pack(fill="x")
        self.nav_frame = nav
        for name, shortcut in (("Dashboard", "Alt+1"), ("Organize", "Alt+2"), ("History", "Alt+3"), ("Settings", "Alt+4")):
            btn = self._button(nav, f"    {name}", "nav", lambda page=name: self._show_page(page), stretch=True)
            btn.pack(fill="x", pady=4)
            self._nav_buttons[name] = btn

        sidebar_bottom = ttk.Frame(self.sidebar, style="Sidebar.TFrame", padding=14)
        sidebar_bottom.pack(side="bottom", fill="x")
        self.sidebar_bottom = sidebar_bottom
        ttk.Separator(sidebar_bottom).pack(fill="x", pady=(0, 12))
        ttk.Label(sidebar_bottom, text="Safe by default", style="SidebarStrong.TLabel").pack(anchor="w")
        ttk.Label(
            sidebar_bottom,
            text="Preview first. Your files only move after you confirm.",
            style="SidebarMuted.TLabel",
            wraplength=180,
            justify="left",
        ).pack(anchor="w", pady=(5, 0))

        self.main_area = ttk.Frame(self.shell, style="App.TFrame")
        self.main_area.pack(side="left", fill="both", expand=True)
        header = ttk.Frame(self.main_area, style="Header.TFrame", padding=(28, 18, 28, 16))
        header.pack(fill="x")
        self.page_title = ttk.Label(header, text="Dashboard", style="PageTitle.TLabel")
        self.page_title.pack(side="left", anchor="center")
        header_right = ttk.Frame(header, style="Header.TFrame")
        header_right.pack(side="right")
        self.theme_header_label = ttk.Label(header_right, text="Appearance", style="HeaderMuted.TLabel")
        self.theme_header_label.pack(side="left", padx=(0, 8))
        self.theme_selector = PillSelector(header_right, self, self.theme_var, ("Light", "Dark"), self._set_theme, width=106)
        self.theme_selector.pack(side="left", padx=(0, 18))
        self.scale_header_label = ttk.Label(header_right, text="Text size", style="HeaderMuted.TLabel")
        self.scale_header_label.pack(side="left", padx=(0, 8))
        self.scale_selector = PillSelector(header_right, self, self.text_size_var, ("100%", "115%", "130%", "150%", "175%"), self._set_text_scale, width=88)
        self.scale_selector.pack(side="left")

        self.content_shell = ttk.Frame(self.main_area, style="Content.TFrame")
        self.content_shell.pack(fill="both", expand=True)
        self.content_canvas = tk.Canvas(
            self.content_shell, bd=0, highlightthickness=0,
            background=self.colors["bg"], yscrollincrement=24
        )
        self.content_canvas.pack(side="left", fill="both", expand=True)
        self.content_scrollbar = ttk.Scrollbar(
            self.content_shell, orient="vertical", style="Vertical.TScrollbar",
            command=self.content_canvas.yview
        )
        self.content_canvas.configure(yscrollcommand=self.content_scrollbar.set)
        self.content = ttk.Frame(self.content_canvas, style="Content.TFrame", padding=(24, 16, 24, 22))
        self._content_window = self.content_canvas.create_window((0, 0), window=self.content, anchor="nw")
        self.content.bind("<Configure>", self._schedule_content_scrollregion)
        self.content_canvas.bind("<Configure>", self._resize_content_window)
        for sequence, callback in (
            ("<MouseWheel>", self._on_content_mousewheel),
            ("<Button-4>", self._on_content_mousewheel),
            ("<Button-5>", self._on_content_mousewheel),
        ):
            func_id = self.root.bind_all(sequence, callback, add="+")
            if func_id:
                self._global_bindings.append((sequence, func_id))
        footer = ttk.Frame(self.main_area, style="Footer.TFrame", padding=(26, 8))
        footer.pack(fill="x", side="bottom")
        self.progress = ttk.Progressbar(footer, mode="indeterminate", length=120)
        self.progress.pack(side="right", padx=(12, 0))
        self.progress.pack_forget()
        self.stop_button = self._button(footer, "Stop task", "secondary", self._cancel_task, state="disabled")
        self.stop_button.pack(side="right", padx=(8, 0))
        ttk.Label(footer, textvariable=self.status_var, style="Status.TLabel").pack(side="left", fill="x", expand=True, anchor="w")

    def _build_pages(self) -> None:
        for page in ("Dashboard", "Organize", "History", "Settings"):
            frame = ttk.Frame(self.content, style="Content.TFrame")
            self._page_frames[page] = frame
        self._build_dashboard(self._page_frames["Dashboard"])
        self._build_organize(self._page_frames["Organize"])
        self._build_history_page(self._page_frames["History"])
        self._build_settings(self._page_frames["Settings"])

    def _build_dashboard(self, parent) -> None:
        ttk.Label(parent, text="Keep your files organized", style="Hero.TLabel").pack(anchor="w", pady=(2, 4))
        dashboard_intro = ttk.Label(parent, text="Scan, preview and sort files by their actual contents — not just their extensions.", style="Muted.TLabel", wraplength=760)
        dashboard_intro.pack(anchor="w", pady=(0, 20))
        self._responsive_wrap_labels.append(dashboard_intro)

        folder_card = self._rounded_panel(parent, padding=20, surface="panel", radius=12)
        folder_card.pack(fill="x", pady=(0, 16))
        ttk.Label(folder_card.content, text="Choose a folder", style="CardTitle.TLabel").pack(anchor="w")
        path_row = ttk.Frame(folder_card.content, style="Card.TFrame")
        path_row.pack(fill="x", pady=(10, 0))
        dashboard_field = self._rounded_panel(path_row, padding=3, surface="panel2", radius=7)
        dashboard_field.pack(side="left", fill="x", expand=True)
        self.dashboard_path = ttk.Entry(dashboard_field.content, textvariable=self.folder_var, style="Flat.TEntry")
        self.dashboard_path.pack(fill="x", expand=True)
        self._button(path_row, "Browse folders", "secondary", self._browse_folder, width=132).pack(side="left", padx=(10, 0))
        folder_tip = ttk.Label(folder_card.content, text="Tip: Downloads is a good place to start. Your home folder and system folders are protected.", style="CardMuted.TLabel", wraplength=800)
        folder_tip.pack(anchor="w", pady=(8, 0))
        self._responsive_wrap_labels.append(folder_tip)

        stats = ttk.Frame(parent, style="Content.TFrame")
        stats.pack(fill="x", pady=(0, 16))
        self.stats_frame = stats
        self.stat_cards = []
        self.stat_card_titles = ("Files checked", "Moves in preview", "Issues", "Available restore runs")
        stat_vars = (self.total_files_var, self.move_count_var, self.issue_count_var, self.history_count_var)
        for idx, (title, var) in enumerate(zip(self.stat_card_titles, stat_vars)):
            stats.columnconfigure(idx, weight=1)
            card = self._rounded_panel(stats, padding=(16, 14), surface="panel", radius=12)
            card.grid(row=0, column=idx, sticky="nsew", padx=(0 if idx == 0 else 7, 0 if idx == 3 else 7), pady=2)
            ttk.Label(card.content, text=title, style="CardMuted.TLabel", wraplength=170).pack(anchor="w")
            ttk.Label(card.content, textvariable=var, style="Metric.TLabel").pack(anchor="w", pady=(6, 0))
            self.stat_cards.append(card)

        actions = ttk.Frame(parent, style="Content.TFrame")
        actions.pack(fill="x", pady=(4, 14))
        self.dashboard_action_buttons = [
            self._button(actions, "Scan folder", "primary", self._scan),
            self._button(actions, "Preview sorting", "secondary", self._preview),
            self._button(actions, "Open organizer", "secondary", lambda: self._show_page("Organize")),
        ]
        for index, button in enumerate(self.dashboard_action_buttons):
            button.pack(side="left", padx=(0 if index == 0 else 7, 0))
        self.dashboard_actions_frame = actions

        note = self._rounded_panel(parent, padding=16, surface="info", radius=12)
        note.pack(fill="x", pady=(8, 0))
        ttk.Label(note.content, text="Nothing is deleted", style="InfoTitle.TLabel").pack(anchor="w")
        safety_note = ttk.Label(note.content, text="Sorting moves files into category folders. YaraSort avoids overwriting existing files and records each successful move so you can restore it later.", style="Info.TLabel", wraplength=800)
        safety_note.pack(anchor="w", pady=(4, 0))
        self._responsive_wrap_labels.append(safety_note)

    def _build_organize(self, parent) -> None:
        ttk.Label(parent, text="Scan and organize", style="Hero.TLabel").pack(anchor="w", pady=(2, 4))
        organize_intro = ttk.Label(parent, text="Choose a folder, review the proposed changes, then apply them when you're ready.", style="Muted.TLabel", wraplength=850)
        organize_intro.pack(anchor="w", pady=(0, 16))
        self._responsive_wrap_labels.append(organize_intro)

        card = self._rounded_panel(parent, padding=20, surface="panel", radius=12)
        card.pack(fill="x", pady=(0, 14))
        ttk.Label(card.content, text="Folder to organize", style="CardTitle.TLabel").pack(anchor="w")
        row = ttk.Frame(card.content, style="Card.TFrame")
        row.pack(fill="x", pady=(8, 4))
        organize_field = self._rounded_panel(row, padding=3, surface="panel2", radius=7)
        organize_field.pack(side="left", fill="x", expand=True)
        self.organize_path = ttk.Entry(organize_field.content, textvariable=self.folder_var, style="Flat.TEntry")
        self.organize_path.pack(fill="x", expand=True)
        self._button(row, "Browse folders", "secondary", self._browse_folder, width=132).pack(side="left", padx=(10, 0))
        ttk.Checkbutton(card.content, text="Include files inside subfolders (advanced)", variable=self.recursive_var).pack(anchor="w", pady=(8, 0))
        recursive_help = ttk.Label(card.content, text="Subfolders are left untouched unless you enable this option. Recursive sorting can flatten files from project folders.", style="CardMuted.TLabel", wraplength=850)
        recursive_help.pack(anchor="w", pady=(4, 0))
        self.recursive_help_label = recursive_help
        self._responsive_wrap_labels.append(recursive_help)
        ttk.Checkbutton(card.content, text="Search inside subfolders when finding duplicates (default on)", variable=self.duplicate_recursive_var).pack(anchor="w", pady=(5, 0))

        buttons = ttk.Frame(parent, style="Content.TFrame")
        buttons.pack(fill="x", pady=(0, 12))
        self.scan_button = self._button(buttons, "Scan only", "secondary", self._scan)
        self.preview_button = self._button(buttons, "Preview changes", "secondary", self._preview)
        self.apply_button = self._button(buttons, "Apply reviewed moves", "primary", self._apply_preview, state="disabled")
        self.duplicates_button = self._button(buttons, "Find duplicates", "secondary", self._find_duplicates)
        self.organize_action_buttons = [self.scan_button, self.preview_button, self.apply_button, self.duplicates_button]
        self.organize_actions_frame = buttons
        for index, button in enumerate(self.organize_action_buttons):
            button.pack(side="left", padx=(0 if index == 0 else 7, 0))

        self.result_heading = ttk.Label(parent, text="Results", style="SectionTitle.TLabel")
        self.result_heading.pack(anchor="w", pady=(4, 8))
        self.result_summary = ttk.Label(parent, text="Scan or preview a folder to see results here.", style="Muted.TLabel")
        self.result_summary.pack(anchor="w", pady=(0, 8))
        tree_frame, self.results_tree = self._make_tree(parent, ("action", "source", "destination"), ("Action / category", "Current location", "New location"), height=15)
        tree_frame.pack(fill="both", expand=True)

    def _build_history_page(self, parent) -> None:
        ttk.Label(parent, text="Move history", style="Hero.TLabel").pack(anchor="w", pady=(2, 4))
        history_intro = ttk.Label(parent, text="Every successful move is recorded. Preview a restore before putting files back.", style="Muted.TLabel", wraplength=850)
        history_intro.pack(anchor="w", pady=(0, 16))
        self._responsive_wrap_labels.append(history_intro)
        controls = ttk.Frame(parent, style="Content.TFrame")
        controls.pack(fill="x", pady=(0, 10))
        self.history_action_buttons = [
            self._button(controls, "Refresh history", "secondary", self._refresh_history),
            self._button(controls, "Preview restore", "secondary", self._preview_undo),
        ]
        self.undo_button = self._button(controls, "Restore selected run", "primary", self._apply_undo, state="disabled")
        self.history_action_buttons.append(self.undo_button)
        self.history_actions_frame = controls
        for index, button in enumerate(self.history_action_buttons):
            button.pack(side="left", padx=(0 if index == 0 else 7, 0))

        ttk.Label(parent, text="Recorded runs", style="SectionTitle.TLabel").pack(anchor="w", pady=(4, 8))
        upper, self.history_tree = self._make_tree(parent, ("run", "moves", "status"), ("Run ID", "Files moved", "Status"), height=8)
        upper.pack(fill="both", expand=True, pady=(0, 12))
        ttk.Label(parent, text="Restore preview", style="SectionTitle.TLabel").pack(anchor="w", pady=(0, 8))
        lower, self.undo_tree = self._make_tree(parent, ("status", "current", "original"), ("Result", "Current location", "Original location"), height=8)
        lower.pack(fill="both", expand=True)
        self.history_tree.bind("<<TreeviewSelect>>", lambda _e: self._on_history_select())

    def _build_settings(self, parent) -> None:
        ttk.Label(parent, text="Preferences and configuration", style="Hero.TLabel").pack(anchor="w", pady=(2, 4))
        settings_intro = ttk.Label(parent, text="The desktop app uses the same YARA rules and TOML configuration as the command-line tool.", style="Muted.TLabel", wraplength=850)
        settings_intro.pack(anchor="w", pady=(0, 16))
        self._responsive_wrap_labels.append(settings_intro)
        appearance = self._rounded_panel(parent, padding=18, surface="panel", radius=12)
        appearance.pack(fill="x", pady=(0, 14))
        ttk.Label(appearance.content, text="Display and accessibility", style="CardTitle.TLabel").pack(anchor="w")
        appearance_row = ttk.Frame(appearance.content, style="Card.TFrame")
        appearance_row.pack(fill="x", pady=(12, 0))
        ttk.Label(appearance_row, text="Color theme", style="App.TLabel").pack(side="left")
        self.settings_theme_selector = PillSelector(appearance_row, self, self.theme_var, ("Light", "Dark"), self._set_theme, width=106)
        self.settings_theme_selector.pack(side="left", padx=(12, 28))
        ttk.Label(appearance_row, text="Text size", style="App.TLabel").pack(side="left")
        self.settings_scale_selector = PillSelector(appearance_row, self, self.text_size_var, ("100%", "115%", "130%", "150%", "175%"), self._set_text_scale, width=88)
        self.settings_scale_selector.pack(side="left", padx=(12, 0))
        ttk.Label(
            appearance.content,
            text="Appearance choices are saved automatically for your next launch. Larger text improves readability across menus, tables, and buttons.",
            style="CardMuted.TLabel", wraplength=850, justify="left",
        ).pack(anchor="w", pady=(10, 0))

        card = self._rounded_panel(parent, padding=18, surface="panel", radius=12)
        card.pack(fill="x", pady=(0, 14))
        ttk.Label(card.content, text="Current configuration", style="CardTitle.TLabel").pack(anchor="w")
        self.config_source_label = ttk.Label(card.content, text=f"Configuration source: {self.cfg.source}", style="CardMuted.TLabel", wraplength=850)
        self.config_source_label.pack(anchor="w", pady=(8, 12))
        self._responsive_wrap_labels.append(self.config_source_label)
        general_settings = (
            f"Folder layout: {self.cfg.layout}",
            f"Unrecognized files folder: {self.cfg.other_folder}",
            f"Duplicate holding folder: {self.cfg.duplicates_folder}",
            f"Default recursive sorting: {'On' if self.cfg.recursive else 'Off'}",
            f"Skip hidden files and folders: {'On' if self.cfg.skip_hidden else 'Off'}",
            f"Minimum file age before sorting: {self.cfg.min_age_seconds:g} seconds",
            f"Maximum file size inspected by YARA: {self.cfg.max_scan_mb} MB",
            f"Excluded names/patterns: {', '.join(self.cfg.exclude) if self.cfg.exclude else 'None'}",
            f"Extra YARA rule paths: {', '.join(self.cfg.extra_rules) if self.cfg.extra_rules else 'None'}",
        )
        for setting in general_settings:
            label = ttk.Label(card.content, text=setting, style="App.TLabel", wraplength=850, justify="left")
            label.pack(anchor="w", pady=2)
            self._responsive_wrap_labels.append(label)
        watch_settings = (
            f"Watch folders: {', '.join(self.cfg.watch_paths) if self.cfg.watch_paths else 'None configured'}",
            f"Watch polling interval: {self.cfg.poll_interval:g} seconds",
            f"Wait for files to settle: {self.cfg.settle_seconds:g} seconds",
            f"Recursive watch: {'On' if self.cfg.watch_recursive else 'Off'}",
        )
        for setting in watch_settings:
            label = ttk.Label(card.content, text=setting, style="App.TLabel", wraplength=850, justify="left")
            label.pack(anchor="w", pady=2)
            self._responsive_wrap_labels.append(label)
        ttk.Label(
            card.content,
            text="These values are read-only in the desktop app. Use the configuration file to change sorting rules and watch behavior.",
            style="CardMuted.TLabel", wraplength=850, justify="left",
        ).pack(anchor="w", pady=(8, 0))

        config_actions = ttk.Frame(card.content, style="Card.TFrame")
        config_actions.pack(anchor="w", pady=(12, 0))
        self._button(config_actions, "Open config file", "secondary", self._open_config).pack(side="left", padx=(0, 10))
        self._button(config_actions, "Create default config", "secondary", self._create_config).pack(side="left")

        safety = self._rounded_panel(parent, padding=16, surface="info", radius=12)
        safety.pack(fill="x")
        ttk.Label(safety.content, text="Safety reminders", style="InfoTitle.TLabel").pack(anchor="w")
        ttk.Label(safety.content, text="• Preview before applying changes.\n• YaraSort does not delete duplicate files.\n• System folders and your home folder are protected.\n• Restore can be blocked if another file now occupies the original location.", style="Info.TLabel", justify="left").pack(anchor="w", pady=(5, 0))

        shortcuts = self._rounded_panel(parent, padding=16, surface="panel", radius=12)
        shortcuts.pack(fill="x", pady=(12, 0))
        ttk.Label(shortcuts.content, text="Keyboard shortcuts", style="CardTitle.TLabel").pack(anchor="w")
        ttk.Label(shortcuts.content, text="Ctrl+O  Browse for a folder\nCtrl+S or F5  Scan the selected folder\nAlt+1 to Alt+4  Switch between Dashboard, Organize, History and Settings", style="CardMuted.TLabel", justify="left").pack(anchor="w", pady=(6, 0))

    def _make_tree(self, parent, columns, headings, height=12):
        outer = self._rounded_panel(parent, padding=8, surface="panel", radius=12)
        tree = ttk.Treeview(outer.content, columns=columns, show="headings", height=height, selectmode="browse")
        width_map = {
            "action": (135, 110),
            "status": (135, 110),
            "source": (360, 220),
            "destination": (440, 260),
            "current": (360, 220),
            "original": (440, 260),
            "run": (230, 170),
            "moves": (115, 90),
        }
        for col, heading in zip(columns, headings):
            tree.heading(col, text=heading)
            width, minimum = width_map.get(col, (190, 110))
            tree.column(col, width=width, minwidth=minimum, stretch=True, anchor="w")
        yscroll = ttk.Scrollbar(
            outer.content, orient="vertical", style="Vertical.TScrollbar", command=tree.yview
        )
        xscroll = ttk.Scrollbar(
            outer.content, orient="horizontal", style="Horizontal.TScrollbar", command=tree.xview
        )
        tree.configure(yscrollcommand=yscroll.set, xscrollcommand=xscroll.set)
        tree.grid(row=0, column=0, sticky="nsew")
        yscroll.grid(row=0, column=1, sticky="ns")
        xscroll.grid(row=1, column=0, sticky="ew")
        outer.content.rowconfigure(0, weight=1)
        outer.content.columnconfigure(0, weight=1)
        return outer, tree

    # ------------------------------------------------------------- appearance

    def _set_theme(self, theme_name: str) -> None:
        dark = theme_name.lower() == "dark"
        self.theme_var.set("Dark" if dark else "Light")
        if dark:
            c = {
                "bg": "#0f1724", "panel": "#172334", "panel2": "#202f43",
                "text": "#edf3fb", "muted": "#a6b5c9", "border": "#2b3c53",
                "accent": "#4b82e8", "accent_hover": "#3b70d2", "info": "#192b45",
                "sidebar": "#111b2a", "selected": "#263f63", "disabled_bg": "#1d2939",
                "disabled_text": "#76879c", "focus": "#91b8ff",
            }
        else:
            c = {
                "bg": "#f5f7fb", "panel": "#ffffff", "panel2": "#f0f4f9",
                "text": "#172437", "muted": "#64748b", "border": "#dfe6ef",
                "accent": "#356fe2", "accent_hover": "#285dc8", "info": "#eaf1ff",
                "sidebar": "#ffffff", "selected": "#e8f0ff", "disabled_bg": "#edf1f6",
                "disabled_text": "#96a2b2", "focus": "#245dcc",
            }
        self.colors = c
        self.root.configure(background=c["bg"])
        if hasattr(self, "content_canvas"):
            self.content_canvas.configure(background=c["bg"])
        st = self.style
        st.configure("App.TFrame", background=c["bg"])
        st.configure("Content.TFrame", background=c["bg"])
        st.configure("Header.TFrame", background=c["panel"])
        st.configure("Footer.TFrame", background=c["panel"])
        st.configure("Sidebar.TFrame", background=c["sidebar"])
        st.configure("Card.TFrame", background=c["panel"], relief="flat", borderwidth=1)
        st.configure("Info.TFrame", background=c["info"], relief="flat")
        st.configure("InputSurface.TFrame", background=c["panel2"], relief="flat")
        st.configure("App.TLabel", background=c["panel"], foreground=c["text"])
        st.configure("Muted.TLabel", background=c["bg"], foreground=c["muted"])
        st.configure("CardMuted.TLabel", background=c["panel"], foreground=c["muted"])
        st.configure("HeaderMuted.TLabel", background=c["panel"], foreground=c["muted"])
        st.configure("Status.TLabel", background=c["panel"], foreground=c["muted"], padding=(2, 3))
        st.configure("Brand.TLabel", background=c["sidebar"], foreground=c["text"], font=("TkDefaultFont", 21, "bold"))
        st.configure("BrandSub.TLabel", background=c["sidebar"], foreground=c["muted"], font=("TkDefaultFont", 8, "bold"))
        st.configure("SidebarStrong.TLabel", background=c["sidebar"], foreground=c["text"], font=("TkDefaultFont", 10, "bold"))
        st.configure("SidebarMuted.TLabel", background=c["sidebar"], foreground=c["muted"])
        st.configure("PageTitle.TLabel", background=c["panel"], foreground=c["text"], font=("TkDefaultFont", 16, "bold"))
        st.configure("Hero.TLabel", background=c["bg"], foreground=c["text"], font=("TkDefaultFont", 23, "bold"))
        st.configure("SectionTitle.TLabel", background=c["bg"], foreground=c["text"], font=("TkDefaultFont", 13, "bold"))
        st.configure("CardTitle.TLabel", background=c["panel"], foreground=c["text"], font=("TkDefaultFont", 12, "bold"))
        st.configure("Metric.TLabel", background=c["panel"], foreground=c["text"], font=("TkDefaultFont", 23, "bold"))
        st.configure("Info.TLabel", background=c["info"], foreground=c["text"])
        st.configure("InfoTitle.TLabel", background=c["info"], foreground=c["text"], font=("TkDefaultFont", 12, "bold"))
        st.configure("TEntry", fieldbackground=c["panel"], foreground=c["text"], insertcolor=c["text"], bordercolor=c["border"], lightcolor=c["border"], darkcolor=c["border"], padding=(10, 5), relief="flat")
        st.map("TEntry", fieldbackground=[("focus", c["panel2"])], bordercolor=[("focus", c["focus"])])
        st.configure("Flat.TEntry", fieldbackground=c["panel2"], foreground=c["text"],
                     insertcolor=c["text"], borderwidth=0, relief="flat", padding=(9, 7))
        st.map("Flat.TEntry", fieldbackground=[("focus", c["panel2"])])
        st.configure("TCheckbutton", background=c["panel"], foreground=c["text"], padding=(2, 5), font="TkDefaultFont")
        st.map("TCheckbutton", background=[("active", c["panel"])], foreground=[("disabled", c["muted"])])
        st.configure("Treeview", background=c["panel"], fieldbackground=c["panel"], foreground=c["text"], bordercolor=c["border"], rowheight=32, relief="flat", font="TkTextFont")
        st.configure("Treeview.Heading", background=c["panel2"], foreground=c["text"], relief="flat", padding=(10, 9), font=("TkDefaultFont", 9, "bold"))
        st.map("Treeview", background=[("selected", c["selected"])], foreground=[("selected", c["text"])])
        scrollbar_options = {
            "background": c["panel2"],
            "troughcolor": c["panel"],
            "bordercolor": c["panel"],
            "arrowcolor": c["muted"],
            # Clam's 3-D scrollbar elements use these highlight/shadow colors;
            # leaving them at the platform defaults creates pale grey thumbs
            # even when the app is in dark mode.
            "lightcolor": c["panel2"],
            "darkcolor": c["panel2"],
            "gripcount": 0,
        }
        scrollbar_map = {
            "background": [("disabled", c["panel2"]), ("active", c["accent"])],
            "troughcolor": [("disabled", c["panel"]), ("!disabled", c["panel"])],
            "arrowcolor": [("disabled", c["muted"]), ("!disabled", c["muted"])],
            "lightcolor": [("disabled", c["panel2"]), ("!disabled", c["panel2"])],
            "darkcolor": [("disabled", c["panel2"]), ("!disabled", c["panel2"])],
        }
        for scrollbar_style in ("Vertical.TScrollbar", "Horizontal.TScrollbar"):
            st.configure(scrollbar_style, **scrollbar_options)
            st.map(scrollbar_style, **scrollbar_map)
        if hasattr(self, "_nav_buttons"):
            self._style_nav()
        for panel in getattr(self, "_rounded_panels", []):
            try:
                if panel.winfo_exists():
                    panel.refresh_appearance()
            except tk.TclError:
                pass
        if hasattr(self, "text_size_var"):
            # _set_text_scale also refreshes registered custom controls, so
            # avoid drawing each control twice on every theme switch.
            self._set_text_scale(self.text_size_var.get())

    def _set_text_scale(self, value: str) -> None:
        self.text_size_var.set(value)
        self._font_scale = {"100%": 1.0, "115%": 1.15, "130%": 1.3, "150%": 1.5, "175%": 1.75}.get(value, 1.0)
        try:
            default = tkfont.nametofont("TkDefaultFont")
            text = tkfont.nametofont("TkTextFont")
            default.configure(size=max(8, round(10 * self._font_scale)))
            text.configure(size=max(8, round(10 * self._font_scale)))
            style_sizes = {
                "Brand.TLabel": 21, "PageTitle.TLabel": 16, "Hero.TLabel": 23,
                "SectionTitle.TLabel": 13, "CardTitle.TLabel": 12, "Metric.TLabel": 23,
            }
            for style_name, base_size in style_sizes.items():
                self.style.configure(style_name, font=("TkDefaultFont", max(9, round(base_size * self._font_scale)), "bold"))
            self.style.configure("Treeview", rowheight=round(32 * self._font_scale))
            self.style.configure("Treeview.Heading", padding=(10, round(9 * self._font_scale)))
        except tk.TclError:
            pass
        for control in tuple(getattr(self, "_custom_controls", [])):
            try:
                if control.winfo_exists():
                    control.refresh_appearance()
                else:
                    self._unregister_custom_control(control)
            except tk.TclError:
                self._unregister_custom_control(control)
        save_gui_preferences(self.theme_var.get(), self.text_size_var.get())

    def _register_custom_control(self, control) -> None:
        self._custom_controls.append(control)

    def _unregister_custom_control(self, control) -> None:
        """Release controls when transient dialogs are destroyed.

        Folder pickers and result dialogs create temporary Canvas controls.
        Keeping those widgets in this registry caused a Tk TclError on the
        next theme change and made each dialog leak references.
        """
        try:
            self._custom_controls.remove(control)
        except ValueError:
            pass

    def _register_panel(self, panel) -> None:
        self._rounded_panels.add(panel)

    def _rounded_panel(self, parent, padding=14, surface="panel", radius=12):
        return RoundedPanel(parent, self, surface=surface, padding=padding, radius=radius)

    def _shape_photo(self, key):
        """Return a cached shape while enforcing both item and byte budgets.

        A count-only cache can still retain hundreds of MiB when its entries
        are full-width panels. Estimate RGBA storage and cap the cache at 12 MiB
        for machines with modest RAM. Large one-off images are returned to the
        widget but are not retained in the shared cache.
        """
        cached = self._shape_image_cache.get(key)
        if cached is not None:
            self._shape_image_cache.move_to_end(key)
            return cached[0]
        import base64
        width, height, fill, outline, radius = key
        png = _rounded_rect_png(width, height, fill, outline, radius)
        photo = tk.PhotoImage(master=self.root, data=base64.b64encode(png))
        estimated_bytes = max(1, int(width) * int(height) * 4)
        if estimated_bytes <= SHAPE_CACHE_MAX_BYTES:
            self._shape_image_cache[key] = (photo, estimated_bytes)
            self._shape_image_cache_bytes += estimated_bytes
            while (len(self._shape_image_cache) > SHAPE_CACHE_MAX_ITEMS
                   or self._shape_image_cache_bytes > SHAPE_CACHE_MAX_BYTES):
                _old_key, (_old_photo, old_bytes) = self._shape_image_cache.popitem(last=False)
                self._shape_image_cache_bytes -= old_bytes
        return photo

    def _close_selector_popups(self) -> None:
        for control in tuple(getattr(self, "_custom_controls", ())):
            if isinstance(control, PillSelector):
                control.close_popup()

    def _window_geometry(self):
        """Return the application window geometry, excluding popup windows."""
        try:
            return (
                self.root.winfo_rootx(), self.root.winfo_rooty(),
                self.root.winfo_width(), self.root.winfo_height(),
            )
        except tk.TclError:
            return None

    def _on_root_configure(self, event=None) -> None:
        if event is not None and event.widget is not self.root:
            return
        current = self._window_geometry()
        for control in tuple(getattr(self, "_custom_controls", ())):
            if not isinstance(control, PillSelector) or control._menu is None:
                continue
            # Ignore delayed Configure notifications if the actual geometry
            # has not changed since the selector opened.
            if control._owner_geometry is not None and current != control._owner_geometry:
                control.close_popup()

    def _on_root_unmap(self, event=None) -> None:
        """Defer unmap handling; override-redirect popups can cause brief unmaps."""
        if event is not None and event.widget is not self.root:
            return
        if self._unmap_after is not None:
            try:
                self.root.after_cancel(self._unmap_after)
            except tk.TclError:
                pass
        try:
            self._unmap_after = self.root.after(180, self._confirm_root_minimized)
        except tk.TclError:
            self._unmap_after = None

    def _on_root_map(self, event=None) -> None:
        if event is not None and event.widget is not self.root:
            return
        if self._unmap_after is not None:
            try:
                self.root.after_cancel(self._unmap_after)
            except tk.TclError:
                pass
            self._unmap_after = None

    def _confirm_root_minimized(self) -> None:
        self._unmap_after = None
        try:
            state = self.root.state()
        except tk.TclError:
            state = "withdrawn"
        if state in ("iconic", "withdrawn"):
            self._close_selector_popups()

    def _on_global_click(self, event=None) -> None:
        """Dismiss an open selector when the user clicks elsewhere."""
        widget = getattr(event, "widget", None)
        try:
            clicked_toplevel = widget.winfo_toplevel() if widget is not None else None
        except tk.TclError:
            clicked_toplevel = None
        for control in tuple(getattr(self, "_custom_controls", ())):
            if not isinstance(control, PillSelector) or control._menu is None:
                continue
            if widget is control or clicked_toplevel is control._menu:
                continue
            control.close_popup()

    def _surface_color(self, parent):
        if isinstance(parent, RoundedPanel):
            return self.colors.get(parent.surface, self.colors["panel"])
        try:
            widget_style = parent.cget("style")
        except Exception:
            widget_style = ""
        if widget_style in ("Sidebar.TFrame",):
            return self.colors["sidebar"]
        if widget_style in ("Header.TFrame", "Footer.TFrame", "Card.TFrame"):
            return self.colors["panel"]
        if widget_style == "Info.TFrame":
            return self.colors["info"]
        if widget_style == "InputSurface.TFrame":
            return self.colors["panel2"]
        # Respect explicitly colored Tk containers (popup rows, dialogs).
        try:
            if isinstance(parent, tk.Frame):
                value = parent.cget("background")
                if value:
                    return value
        except (tk.TclError, TypeError):
            pass
        return self.colors["bg"]

    def _button(self, parent, text, variant, command, state="normal", width=None, stretch=False):
        return RoundedButton(parent, self, text, command, variant=variant, state=state, stretch=stretch, width=width)

    def _style_nav(self) -> None:
        for name, button in self._nav_buttons.items():
            button.set_variant("nav_active" if name == self._active_page else "nav")

    def _resize_content_window(self, event) -> None:
        self.content_canvas.itemconfigure(self._content_window, width=event.width)
        self._schedule_content_scrollregion()

    def _schedule_content_scrollregion(self, _event=None) -> None:
        """Coalesce geometry events instead of forcing a nested Tk layout pass."""
        if self._scroll_update_after is not None:
            return
        try:
            self._scroll_update_after = self.root.after_idle(self._update_content_scrollregion)
        except tk.TclError:
            self._scroll_update_after = None

    def _update_content_scrollregion(self, _event=None) -> None:
        self._scroll_update_after = None
        if not hasattr(self, "content_canvas") or not self.content_canvas.winfo_exists():
            return
        bounds = self.content_canvas.bbox("all")
        if bounds:
            self.content_canvas.configure(scrollregion=bounds)
            content_height = max(bounds[3] - bounds[1], self.content.winfo_reqheight())
            viewport_height = self.content_canvas.winfo_height()
            if viewport_height > 1 and content_height > viewport_height + 4:
                if not self.content_scrollbar.winfo_ismapped():
                    self.content_scrollbar.pack(side="right", fill="y")
            elif self.content_scrollbar.winfo_ismapped():
                self.content_scrollbar.pack_forget()

    def _on_root_destroy(self, event=None) -> None:
        if event is not None and getattr(event, "widget", None) is not self.root:
            return
        if self._destroying:
            return
        self._destroying = True
        # bind_all registrations survive widget destruction unless explicitly
        # removed. Repeatedly opening YaraSort in one Python process must not
        # accumulate stale callbacks or keep previous app instances alive.
        for sequence, func_id in tuple(getattr(self, "_global_bindings", ())):
            try:
                self.root._unbind(("bind", "all", sequence), func_id)
            except (tk.TclError, AttributeError):
                pass
        self._global_bindings = []
        for name in ("_responsive_after", "_scroll_update_after", "_drain_after", "_history_poll_after", "_unmap_after"):
            job = getattr(self, name, None)
            if job is not None:
                try:
                    self.root.after_cancel(job)
                except tk.TclError:
                    pass
                setattr(self, name, None)
        try:
            self.progress.stop()
        except (tk.TclError, AttributeError):
            pass
        for control in tuple(getattr(self, "_custom_controls", ())):
            try:
                job = getattr(control, "_draw_after", None)
                if job is not None:
                    self.root.after_cancel(job)
                    control._draw_after = None
                control.close_popup()
                if hasattr(control, "_bg_photo"):
                    control._bg_photo = None
            except (tk.TclError, AttributeError):
                pass
        for panel in tuple(getattr(self, "_rounded_panels", ())):
            try:
                job = getattr(panel, "_draw_after", None)
                if job is not None:
                    self.root.after_cancel(job)
                    panel._draw_after = None
                panel._photo = None
            except (tk.TclError, AttributeError):
                pass
        for _tree_key, job in tuple(getattr(self, "_tree_population_after", {}).items()):
            try:
                self.root.after_cancel(job)
            except tk.TclError:
                pass
        self._tree_population_after = {}
        # Drop all PhotoImage references while Tk is still alive so their
        # destructors never try to access a destroyed Tcl interpreter.
        try:
            self._shape_image_cache.clear()
            self._shape_image_cache_bytes = 0
        except Exception:
            pass

    def _schedule_responsive_layout(self, event=None) -> None:
        if self._destroying or (event is not None and getattr(event, "widget", None) is not self.root):
            return
        if self._responsive_after is not None:
            try:
                self.root.after_cancel(self._responsive_after)
            except tk.TclError:
                pass
        try:
            # Resize storms should render once, after the user pauses dragging.
            self._responsive_after = self.root.after(90, self._apply_responsive_layout)
        except tk.TclError:
            self._responsive_after = None

    def _layout_action_buttons(self, parent, buttons, compact: bool) -> None:
        for button in buttons:
            button.pack_forget()
            button.grid_forget()
        if compact:
            columns = 2
            for column in range(columns):
                parent.columnconfigure(column, weight=1, uniform="actions")
            for index, button in enumerate(buttons):
                button.grid(row=index // columns, column=index % columns, sticky="ew",
                            padx=(0 if index % columns == 0 else 6, 0), pady=4)
        else:
            for column in range(max(1, len(buttons))):
                parent.columnconfigure(column, weight=0, uniform="")
            for index, button in enumerate(buttons):
                button.pack(side="left", padx=(0 if index == 0 else 7, 0), pady=2)

    def _apply_responsive_layout(self) -> None:
        self._responsive_after = None
        if not self.root.winfo_exists():
            return
        width = max(1, self.root.winfo_width())
        mode = "compact" if width < 900 else "medium" if width < 1120 else "wide"
        compact = mode == "compact"
        medium = mode == "medium"
        sidebar_width = 82 if compact else 188 if medium else 226
        content_padding_x = 12 if compact else 18 if medium else 24
        wrap_width = max(260, min(850, width - sidebar_width - 2 * content_padding_x - 84))
        for label in tuple(self._responsive_wrap_labels):
            try:
                if label.winfo_exists():
                    label.configure(wraplength=wrap_width)
            except tk.TclError:
                pass
        if mode == self._responsive_mode:
            return
        self._responsive_mode = mode

        self.sidebar.configure(width=sidebar_width)
        self.brand.configure(padding=(10, 18, 10, 20) if compact else (16, 22, 14, 24) if medium else (20, 26, 16, 28))
        self.nav_frame.configure(padding=(6, 6, 6, 10) if compact else (10, 6, 10, 10) if medium else (12, 6, 12, 10))
        self.brand_label.configure(font=("TkDefaultFont", 15 if compact else 19 if medium else 21, "bold"))
        if compact:
            self.brand_label.configure(text="Yara")
            self.brand_sub_label.pack_forget()
            self.sidebar_bottom.pack_forget()
            nav_text = {"Dashboard": "Home", "Organize": "Sort", "History": "History", "Settings": "Settings"}
        else:
            self.brand_label.configure(text="YaraSort")
            if not self.brand_sub_label.winfo_manager():
                self.brand_sub_label.pack(anchor="w", pady=(4, 0))
            if not self.sidebar_bottom.winfo_manager():
                self.sidebar_bottom.pack(side="bottom", fill="x")
            nav_text = {name: name for name in self._nav_buttons}
        for name, button in self._nav_buttons.items():
            button.set_text(nav_text[name])

        if compact:
            self.theme_header_label.configure(text="Theme")
            self.scale_header_label.configure(text="Text")
            self.theme_selector.pack_configure(padx=(0, 8))
        elif medium:
            self.theme_header_label.configure(text="Theme")
            self.scale_header_label.configure(text="Text size")
            self.theme_selector.pack_configure(padx=(0, 12))
        else:
            self.theme_header_label.configure(text="Appearance")
            self.scale_header_label.configure(text="Text size")
            self.theme_selector.pack_configure(padx=(0, 18))

        content_padding = (12, 12, 12, 18) if compact else (18, 14, 18, 20) if medium else (24, 16, 24, 22)
        self.content.configure(padding=content_padding)

        columns = 2 if compact or medium else 4
        for index, card in enumerate(self.stat_cards):
            row = index // columns
            column = index % columns
            card.grid_configure(row=row, column=column, sticky="nsew", padx=5, pady=5)
        for column in range(4):
            self.stats_frame.columnconfigure(column, weight=1 if column < columns else 0)
        self.stats_frame.rowconfigure(0, weight=1)
        if columns == 2:
            self.stats_frame.columnconfigure(0, weight=1, uniform="metrics")
            self.stats_frame.columnconfigure(1, weight=1, uniform="metrics")
            self.stats_frame.columnconfigure(2, weight=0, uniform="")
            self.stats_frame.columnconfigure(3, weight=0, uniform="")
        else:
            for column in range(4):
                self.stats_frame.columnconfigure(column, weight=1, uniform="metrics")

        self._layout_action_buttons(self.dashboard_actions_frame, self.dashboard_action_buttons, compact or medium)
        self._layout_action_buttons(self.organize_actions_frame, self.organize_action_buttons, compact or medium)
        self._layout_action_buttons(self.history_actions_frame, self.history_action_buttons, compact)
        self._schedule_content_scrollregion()

    def _on_content_mousewheel(self, event):
        if not hasattr(self, "content_canvas"):
            return None
        try:
            grabber = self.root.grab_current()
            if grabber is not None and grabber.winfo_toplevel() is not self.root:
                return None  # Do not scroll the background while a modal is open.
            x, y = self.root.winfo_pointerxy()
            canvas_x = self.content_canvas.winfo_rootx()
            canvas_y = self.content_canvas.winfo_rooty()
            inside = (
                canvas_x <= x < canvas_x + self.content_canvas.winfo_width()
                and canvas_y <= y < canvas_y + self.content_canvas.winfo_height()
            )
            if not inside:
                return None
            widget = event.widget
            while widget is not None and widget is not self.root:
                if isinstance(widget, ttk.Treeview):
                    return None  # Leave wheel scrolling to the focused tree/table.
                widget = getattr(widget, "master", None)
            if getattr(event, "num", None) == 4:
                amount = -3
            elif getattr(event, "num", None) == 5:
                amount = 3
            else:
                delta = getattr(event, "delta", 0)
                amount = -1 if delta > 0 else 1 if delta < 0 else 0
            if amount:
                self.content_canvas.yview_scroll(amount, "units")
                return "break"
        except tk.TclError:
            return None
        return None

    def _show_page(self, name: str) -> None:
        if name not in self._page_frames:
            raise ValueError(f"Unknown page: {name}")
        self._active_page = name
        for frame in self._page_frames.values():
            frame.pack_forget()
        self._page_frames[name].pack(fill="both", expand=True)
        self.page_title.configure(text=name)
        if hasattr(self, "content_canvas"):
            self.content_canvas.yview_moveto(0)
            self._schedule_content_scrollregion()
        self._style_nav()
        if name == "History" and self._history_dirty:
            self._refresh_history()

    # --------------------------------------------------------------- helpers

    def _invalidate_preview(self, *_args) -> None:
        """Invalidate a preview whenever its folder or traversal mode changes."""
        if self.current_preview is None:
            return
        self.current_preview = None
        self.move_count_var.set("—")
        if hasattr(self, "apply_button"):
            self.apply_button.configure(state="disabled")
        if hasattr(self, "results_tree"):
            self._clear_tree(self.results_tree)
            self._set_results_headings("Action", "Current location", "New location")
            self.result_heading.configure(text="Preview needs refreshing")
            self.result_summary.configure(
                text="The selected folder or subfolder setting changed. Create a new preview before applying moves."
            )
        self.status_var.set("Selection changed. Create a new preview before applying moves.")

    def _selected_folder(self) -> Path:
        raw = self.folder_var.get().strip()
        if not raw:
            raise ValueError("Choose a folder first.")
        return Path(raw).expanduser()

    def _browse_folder(self) -> None:
        initial = Path(self.folder_var.get().strip() or Path.home()).expanduser()
        if not initial.is_dir():
            initial = initial.parent if initial.parent.is_dir() else Path.home()
        self._open_folder_picker(initial)

    def _open_folder_picker(self, initial: Path) -> None:
        """Show a spacious, themed folder-only picker instead of the platform's tiny dialog."""
        dialog = tk.Toplevel(self.root)
        dialog.title("Choose a folder")
        dialog.configure(background=self.colors["bg"])
        dialog.transient(self.root)
        dialog.resizable(True, True)
        sw, sh = dialog.winfo_screenwidth(), dialog.winfo_screenheight()
        min_width = min(540, max(320, sw - 24))
        min_height = min(400, max(280, sh - 24))
        width = min(sw - 16, min(940, max(min_width, sw - 48)))
        height = min(sh - 16, min(680, max(min_height, sh - 72)))
        x, y = max(0, (sw - width) // 2), max(0, (sh - height) // 2)
        dialog.geometry(f"{width}x{height}+{x}+{y}")
        dialog.minsize(min_width, min_height)

        current = tk.StringVar(value=str(initial.resolve()))
        status = tk.StringVar(value="Double-click a folder to open it, then choose the current folder.")
        outer = ttk.Frame(dialog, style="Content.TFrame", padding=22)
        outer.pack(fill="both", expand=True)
        ttk.Label(outer, text="Choose a folder", style="Hero.TLabel").pack(anchor="w")
        ttk.Label(outer, text="Select the folder YaraSort should scan. This picker only selects folders; it does not change files.", style="Muted.TLabel", wraplength=850).pack(anchor="w", pady=(5, 16))

        path_card = self._rounded_panel(outer, padding=12, surface="panel", radius=10)
        path_card.pack(fill="x", pady=(0, 12))
        path_row = ttk.Frame(path_card.content, style="Card.TFrame")
        path_row.pack(fill="x")
        path_field = self._rounded_panel(path_row, padding=3, surface="panel2", radius=7)
        path_field.pack(side="left", fill="x", expand=True)
        path_entry = ttk.Entry(path_field.content, textvariable=current, style="Flat.TEntry")
        path_entry.pack(fill="x", expand=True)

        body = ttk.Frame(outer, style="Content.TFrame")
        quick = self._rounded_panel(body, padding=12, surface="panel", radius=10)
        quick.configure(width=190)
        quick.pack(side="left", fill="y", padx=(0, 12))
        quick.pack_propagate(False)
        ttk.Label(quick.content, text="Quick locations", style="CardTitle.TLabel").pack(anchor="w", pady=(2, 10))
        listing = self._rounded_panel(body, padding=10, surface="panel", radius=10)
        listing.pack(side="left", fill="both", expand=True)
        ttk.Label(listing.content, text="Folders", style="CardTitle.TLabel").pack(anchor="w", pady=(2, 8))
        tree_frame = ttk.Frame(listing.content, style="Card.TFrame", padding=2)
        tree_frame.pack(fill="both", expand=True)
        tree = ttk.Treeview(tree_frame, columns=("kind",), show="tree headings", selectmode="browse")
        tree.heading("#0", text="Folder name", anchor="w")
        tree.heading("kind", text="Type", anchor="w")
        tree.column("#0", minwidth=180, width=480, stretch=True)
        tree.column("kind", minwidth=90, width=110, stretch=False)
        yscroll = ttk.Scrollbar(
            tree_frame, orient="vertical", style="Vertical.TScrollbar", command=tree.yview
        )
        tree.configure(yscrollcommand=yscroll.set)
        tree.pack(side="left", fill="both", expand=True)
        yscroll.pack(side="right", fill="y")

        navigation = {"generation": 0, "cancel_event": None}

        def navigate(path_value):
            try:
                target = Path(path_value).expanduser().resolve(strict=True)
                if not target.is_dir():
                    raise NotADirectoryError(f"Not a folder: {target}")
            except (OSError, RuntimeError, ValueError) as exc:
                status.set(str(exc))
                return

            previous_cancel = navigation.get("cancel_event")
            if previous_cancel is not None:
                previous_cancel.set()
            navigation["generation"] += 1
            generation = navigation["generation"]
            cancel_scan = threading.Event()
            navigation["cancel_event"] = cancel_scan
            current.set(str(target))
            tree.delete(*tree.get_children())
            status.set(f"Loading folders in {target}…")
            result_queue = queue.Queue(maxsize=1)

            def scan_directory():
                try:
                    def directory_names():
                        with os.scandir(target) as entries:
                            for entry in entries:
                                if cancel_scan.is_set():
                                    return
                                try:
                                    if entry.is_dir(follow_symlinks=False):
                                        yield entry.name
                                except OSError:
                                    continue

                    # Keep the picker responsive and memory-bounded even when
                    # opening locations such as / or a mounted media directory.
                    # The editable path bar remains available for direct entry.
                    folders = heapq.nsmallest(
                        FOLDER_PICKER_MAX_ROWS + 1, directory_names(), key=str.casefold
                    )
                    truncated = len(folders) > FOLDER_PICKER_MAX_ROWS
                    folders = folders[:FOLDER_PICKER_MAX_ROWS]
                    if not cancel_scan.is_set():
                        result_queue.put((folders, truncated, None))
                except OSError as exc:
                    if not cancel_scan.is_set():
                        result_queue.put((None, False, exc))

            threading.Thread(target=scan_directory, name="yarasort-folder-picker", daemon=True).start()

            def poll_result():
                try:
                    if not dialog.winfo_exists():
                        return
                except tk.TclError:
                    return
                if generation != navigation["generation"]:
                    return
                try:
                    folders, truncated, error = result_queue.get_nowait()
                except queue.Empty:
                    dialog.after(40, poll_result)
                    return
                if error is not None:
                    status.set(f"Cannot read this folder: {error}")
                    return
                index = 0
                def insert_batch():
                    nonlocal index
                    if generation != navigation["generation"]:
                        return
                    try:
                        if not dialog.winfo_exists():
                            return
                        end = min(index + 100, len(folders))
                        for name in folders[index:end]:
                            tree.insert("", "end", text=name, values=("Folder",))
                        index = end
                        if index < len(folders):
                            dialog.after(1, insert_batch)
                        else:
                            if truncated:
                                status.set(
                                    f"Showing the first {len(folders):,} folders in {target}. "
                                    "Use the path field to enter a folder directly."
                                )
                            else:
                                status.set(f"{len(folders):,} folder(s) in {target}")
                            path_entry.selection_clear()
                    except tk.TclError:
                        return
                dialog.after_idle(insert_batch)

            dialog.after(40, poll_result)

        def go_to_path(_event=None):
            navigate(current.get())
            return "break"

        def go_up():
            path = Path(current.get())
            navigate(path.parent if path.parent != path else path)

        def open_selected(_event=None):
            selected = tree.selection()
            if selected:
                name = tree.item(selected[0], "text")
                navigate(Path(current.get()) / name)
            return "break"

        def quick_location(path):
            if path.is_dir():
                navigate(path)
            else:
                status.set(f"Location does not exist: {path}")

        for label, candidate in (
            ("Home", Path.home()),
            ("Downloads", Path.home() / "Downloads"),
            ("Documents", Path.home() / "Documents"),
            ("Desktop", Path.home() / "Desktop"),
            ("Pictures", Path.home() / "Pictures"),
            ("Videos", Path.home() / "Videos"),
        ):
            if candidate.is_dir():
                self._button(quick.content, label, "secondary", lambda path=candidate: quick_location(path), stretch=True).pack(fill="x", pady=4)

        path_actions = ttk.Frame(path_row, style="Card.TFrame")
        path_actions.pack(side="right", padx=(10, 0))
        self._button(path_actions, "Up one level", "secondary", go_up).pack(side="left", padx=(0, 8))
        self._button(path_actions, "Go", "secondary", go_to_path).pack(side="left")
        path_entry.bind("<Return>", go_to_path)
        tree.bind("<Double-1>", open_selected)
        tree.bind("<Return>", open_selected)

        def adapt_picker_layout(_event=None):
            try:
                available_width = dialog.winfo_width()
                compact_picker = available_width < 720
                quick.configure(width=132 if compact_picker else 190)
                tree.column("#0", minwidth=130 if compact_picker else 180,
                            width=max(180 if compact_picker else 260, available_width - (420 if compact_picker else 500)))
                tree.column("kind", minwidth=66 if compact_picker else 90,
                            width=72 if compact_picker else 110, stretch=False)
            except tk.TclError:
                return

        dialog.bind("<Configure>", adapt_picker_layout, add="+")
        dialog.after_idle(adapt_picker_layout)

        status_card = self._rounded_panel(outer, padding=(10, 6), surface="info", radius=10)
        status_card.pack(fill="x", pady=(12, 8))
        ttk.Label(status_card.content, textvariable=status, style="Info.TLabel", wraplength=860).pack(anchor="w")
        footer = ttk.Frame(outer, style="Content.TFrame")
        footer.pack(fill="x", side="bottom")
        self._button(footer, "Cancel", "secondary", lambda: close_picker()).pack(side="right", padx=(8, 0))
        def choose_current():
            chosen = Path(current.get()).expanduser()
            if chosen.is_dir():
                self.folder_var.set(str(chosen.resolve()))
                close_picker()
            else:
                messagebox.showerror("Folder not found", "Choose an existing folder first.", parent=dialog)
        choose = self._button(footer, "Choose this folder", "primary", choose_current)
        choose.pack(side="right")
        body.pack(fill="both", expand=True)
        def release_picker_grab(event=None):
            if event is not None and getattr(event, "widget", None) is not dialog:
                return
            try:
                if str(dialog.grab_current()) == str(dialog):
                    dialog.grab_release()
            except tk.TclError:
                pass

        def close_picker():
            cancel_scan = navigation.get("cancel_event")
            if cancel_scan is not None:
                cancel_scan.set()
            navigation["generation"] += 1
            release_picker_grab()
            try:
                dialog.destroy()
            except tk.TclError:
                pass

        dialog.bind("<Destroy>", release_picker_grab, add="+")
        dialog.bind("<Escape>", lambda _event: close_picker())
        dialog.protocol("WM_DELETE_WINDOW", close_picker)
        # The explicit Cancel button uses the same cleanup path.
        navigate(initial)
        dialog.grab_set()
        choose.focus_set()

    @staticmethod
    def _rule_path_signature(path: Path) -> tuple:
        try:
            metadata = path.stat()
            return (
                str(path), metadata.st_dev, metadata.st_ino, metadata.st_size,
                metadata.st_mtime_ns, metadata.st_ctime_ns,
            )
        except OSError:
            return (str(path), None)

    def _classifier_signature(self) -> tuple:
        """Fingerprint the bundled and custom rule sources for GUI reuse.

        Compiling YARA is relatively expensive. Reuse the compiled classifier
        between Scan, Preview, and Duplicate actions, but notice rule edits or
        files added/removed from a custom rules directory.
        """
        paths = [bundled_rules_path()]
        for raw in self.cfg.extra_rules:
            candidate = Path(raw).expanduser()
            if candidate.is_dir():
                paths.append(candidate)
                try:
                    paths.extend(
                        sorted(item for item in candidate.iterdir()
                               if item.is_file() and item.suffix.lower() in (".yar", ".yara"))
                    )
                except OSError:
                    pass
            else:
                paths.append(candidate)
        source_signatures = tuple(self._rule_path_signature(path) for path in paths)
        return (
            tuple(self.cfg.categories), tuple(self.cfg.extra_rules),
            self.cfg.max_scan_mb, self.cfg.other_folder, source_signatures,
        )

    def _classifier(self) -> Classifier:
        signature = self._classifier_signature()
        if signature != self._classifier_cache_key or self._classifier_cache_value is None:
            self._classifier_cache_value = Classifier(
                self.cfg.categories, self.cfg.extra_rules,
                self.cfg.max_scan_mb * 1024 * 1024, self.cfg.other_folder,
            )
            self._classifier_cache_key = signature
        return self._classifier_cache_value

    def _cancel_tree_population(self, key: int) -> None:
        job = self._tree_population_after.pop(key, None)
        if job is not None:
            try:
                self.root.after_cancel(job)
            except tk.TclError:
                pass

    def _clear_tree(self, tree) -> None:
        key = id(tree)
        self._cancel_tree_population(key)
        self._tree_population_generation[key] = self._tree_population_generation.get(key, 0) + 1
        children = tree.get_children()
        if children:
            tree.delete(*children)

    def _populate_tree(self, tree, rows, batch_size: int = 80, on_complete=None) -> None:
        """Insert table rows in small UI-thread batches to keep the window alive."""
        key = id(tree)
        self._cancel_tree_population(key)
        generation = self._tree_population_generation.get(key, 0) + 1
        self._tree_population_generation[key] = generation
        position = 0

        def insert_batch():
            nonlocal position
            self._tree_population_after.pop(key, None)
            if generation != self._tree_population_generation.get(key):
                return
            try:
                if not tree.winfo_exists():
                    return
                end = min(position + batch_size, len(rows))
                for row in rows[position:end]:
                    tree.insert("", "end", values=tuple(row))
                position = end
                if position < len(rows):
                    self._tree_population_after[key] = self.root.after(1, insert_batch)
                elif on_complete is not None:
                    on_complete()
            except tk.TclError:
                self._tree_population_after.pop(key, None)
                return

        self._tree_population_after[key] = self.root.after_idle(insert_batch)

    def _task_action_controls(self):
        controls = []
        seen = set()
        for attr in ("dashboard_action_buttons", "organize_action_buttons", "history_action_buttons"):
            for control in getattr(self, attr, ()):
                if id(control) not in seen:
                    seen.add(id(control))
                    controls.append(control)
        return controls

    def _set_busy(self, busy: bool, title: str = "") -> None:
        self._busy = busy
        self.task_var.set(title)
        if busy:
            self._busy_button_states = [
                (control, getattr(control, "_button_state", "normal"))
                for control in self._task_action_controls()
            ]
            for control, _previous_state in self._busy_button_states:
                control.configure(state="disabled")
            self.progress.pack(side="right", padx=(12, 0))
            # A slower animation avoids burning CPU on low-end desktops.
            self.progress.start(120)
            self.stop_button.configure(state="normal" if self._can_cancel else "disabled")
        else:
            self.progress.stop()
            self.progress.pack_forget()
            self.stop_button.configure(state="disabled")
            for control, previous_state in self._busy_button_states:
                try:
                    if control.winfo_exists():
                        control.configure(state=previous_state)
                except tk.TclError:
                    pass
            self._busy_button_states = []
            # State may have changed while controls were disabled (for example,
            # the user edited the folder or selected a different history run).
            # Recompute the two stateful actions instead of restoring stale UI state.
            if hasattr(self, "apply_button"):
                preview = self.current_preview
                valid_preview = bool(preview and preview.get("moves"))
                if valid_preview:
                    try:
                        valid_preview = (
                            self._selected_folder().resolve() == preview["folder"]
                            and self.recursive_var.get() == preview["recursive"]
                        )
                    except (OSError, RuntimeError, ValueError):
                        valid_preview = False
                self.apply_button.configure(state="normal" if valid_preview else "disabled")
            if hasattr(self, "undo_button") and hasattr(self, "history_tree"):
                selected = self.history_tree.selection()
                undo_available = False
                if selected:
                    values = self.history_tree.item(selected[0], "values")
                    undo_available = bool(values and len(values) > 2 and values[2] == "Available")
                self.undo_button.configure(state="normal" if undo_available else "disabled")
            self._cancel_event = None
            self._can_cancel = False

    def _start_task(self, title: str, task: Callable, on_success: Callable, cancellable: bool = True) -> None:
        if self._busy:
            self.status_var.set("A task is already running. Wait for it to finish or stop it before starting another task.")
            return
        if self._history_loading:
            # Re-read after the foreground operation so a move cannot race the
            # history snapshot currently being collected in the background.
            self._history_dirty = True
        # Bound queued progress messages so a fast scan cannot grow RAM use.
        self._events = queue.Queue(maxsize=32)
        self._cancel_event = threading.Event()
        self._can_cancel = cancellable
        cancel_event = self._cancel_event
        self._set_busy(True, title)
        self.status_var.set(title)

        def worker() -> None:
            try:
                result = task(cancel_event, self._events)
                self._events.put(("success", result))
            except TaskCancelled:
                self._events.put(("cancelled", None))
            except Exception as exc:  # report the original error on the UI thread
                self._events.put(("error", exc))

        threading.Thread(target=worker, name="yarasort-gui-task", daemon=True).start()
        self._drain_after = self.root.after(60, lambda: self._drain_events(on_success))

    def _drain_events(self, on_success: Callable) -> None:
        self._drain_after = None
        if self._destroying or not self.root.winfo_exists():
            return
        terminal = False
        while True:
            try:
                kind, payload = self._events.get_nowait()
            except queue.Empty:
                break
            if kind == "progress":
                self.status_var.set(str(payload))
            elif kind == "success":
                terminal = True
                self._set_busy(False)
                on_success(payload)
            elif kind == "cancelled":
                terminal = True
                self._set_busy(False)
                self.status_var.set("Task stopped. No changes were applied.")
            elif kind == "error":
                terminal = True
                self._set_busy(False)
                if self._history_loading:
                    self._history_loading = False
                    self._history_dirty = True
                self.status_var.set("Task failed. See the error message.")
                messagebox.showerror("YaraSort", str(payload), parent=self.root)
        if terminal and self._close_after_task:
            self.root.destroy()
            return
        if terminal and self._history_dirty and not self._history_loading:
            self.root.after_idle(self._refresh_history)
        if self._busy:
            self._drain_after = self.root.after(60, lambda: self._drain_events(on_success))

    @staticmethod
    def _post_progress(events: queue.Queue, message: str) -> None:
        """Post best-effort progress without allowing an unbounded queue."""
        try:
            events.put_nowait(("progress", message))
        except queue.Full:
            pass

    def _cancel_task(self) -> None:
        if self._busy and self._can_cancel and self._cancel_event is not None:
            self._cancel_event.set()
            self.stop_button.configure(state="disabled")
            self.status_var.set("Stopping safely…")

    def _on_close(self) -> None:
        if self._busy:
            if messagebox.askyesno("Task in progress", "A task is still running. Close YaraSort when it finishes?", parent=self.root):
                self._close_after_task = True
                if self._can_cancel and self._cancel_event is not None:
                    self._cancel_event.set()
                self.status_var.set("Finishing the current task before closing…")
            return
        self.root.destroy()

    def _set_results_headings(self, first: str, second: str, third: str) -> None:
        for column, label in zip(("action", "source", "destination"), (first, second, third)):
            self.results_tree.heading(column, text=label)

    def _show_results(self, rows, summary: str, heading: str = "Results", total_rows: Optional[int] = None) -> None:
        self._clear_tree(self.results_tree)
        display_rows = rows[:1500]
        self._populate_tree(self.results_tree, display_rows, batch_size=75)
        self.result_heading.configure(text=heading)
        shown = min(len(display_rows), 1500)
        total = len(rows) if total_rows is None else total_rows
        suffix = f" Showing the first {shown:,} of {total:,} rows." if total > shown else ""
        self.result_summary.configure(text=summary + suffix)

    def _show_operation_report(
        self,
        title: str,
        heading: str,
        summary: str,
        details: Optional[list[str]] = None,
    ) -> None:
        """Show operation results in a readable, resizable, theme-aware window."""
        details = details or []
        report_lines = [summary]
        if details:
            report_lines.extend(["", "Details:", *details])
        report_text = "\n".join(report_lines)

        dialog = tk.Toplevel(self.root)
        dialog.title(title)
        dialog.configure(background=self.colors["bg"])
        dialog.transient(self.root)
        dialog.resizable(True, True)
        screen_width = self.root.winfo_screenwidth()
        screen_height = self.root.winfo_screenheight()
        width = min(screen_width - 16, max(360, min(820, screen_width - 80)))
        height = min(screen_height - 16, max(320, min(580, screen_height - 100)))
        self.root.update_idletasks()
        x = max(10, self.root.winfo_rootx() + (self.root.winfo_width() - width) // 2)
        y = max(10, self.root.winfo_rooty() + (self.root.winfo_height() - height) // 2)
        dialog.geometry(f"{width}x{height}+{x}+{y}")
        dialog.minsize(min(560, width), min(360, height))

        outer = ttk.Frame(dialog, style="Content.TFrame", padding=20)
        outer.pack(fill="both", expand=True)
        ttk.Label(outer, text=heading, style="Hero.TLabel").pack(anchor="w", pady=(0, 8))
        ttk.Label(
            outer,
            text=summary,
            style="Muted.TLabel",
            wraplength=width - 80,
            justify="left",
        ).pack(anchor="w", pady=(0, 12))

        body = self._rounded_panel(outer, padding=8, surface="panel", radius=10)
        body.pack(fill="both", expand=True)
        report = tk.Text(
            body.content,
            wrap="word",
            height=14,
            relief="flat",
            borderwidth=0,
            padx=10,
            pady=10,
            background=self.colors["panel"],
            foreground=self.colors["text"],
            insertbackground=self.colors["text"],
            font=("TkTextFont", max(9, round(10 * self._font_scale))),
            state="normal",
        )
        scrollbar = ttk.Scrollbar(
            body.content, orient="vertical", style="Vertical.TScrollbar", command=report.yview
        )
        report.configure(yscrollcommand=scrollbar.set)
        report.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        report.insert("1.0", report_text)
        report.configure(state="disabled")

        buttons = ttk.Frame(outer, style="Content.TFrame")
        buttons.pack(fill="x", pady=(14, 0))

        def copy_report() -> None:
            dialog.clipboard_clear()
            dialog.clipboard_append(report_text)
            self.status_var.set("Operation report copied to clipboard.")

        self._button(buttons, "Copy report", "secondary", copy_report).pack(side="left")

        def close_report():
            try:
                if str(dialog.grab_current()) == str(dialog):
                    dialog.grab_release()
                dialog.destroy()
            except tk.TclError:
                pass

        def release_report_grab(event=None):
            if event is not None and getattr(event, "widget", None) is not dialog:
                return
            try:
                if str(dialog.grab_current()) == str(dialog):
                    dialog.grab_release()
            except tk.TclError:
                pass

        close = self._button(buttons, "Close", "primary", close_report)
        close.pack(side="right")
        dialog.bind("<Destroy>", release_report_grab, add="+")
        dialog.bind("<Escape>", lambda _event: close_report())
        dialog.bind("<Control-c>", lambda _event: copy_report())
        dialog.protocol("WM_DELETE_WINDOW", close_report)
        dialog.grab_set()
        close.focus_set()

    # --------------------------------------------------------------- scan

    def _scan(self) -> None:
        starting_page = self._active_page
        try:
            folder = check_safe_target(self._selected_folder())
        except Exception as exc:
            messagebox.showerror("Cannot scan this folder", str(exc), parent=self.root)
            return
        recursive = self.recursive_var.get()

        def task(cancel, events):
            classifier = self._classifier()
            counts = defaultdict(lambda: [0, 0])
            rows = []
            errors = 0
            checked = 0
            for index, path in enumerate(iter_candidates(folder, self.cfg, recursive=recursive, min_age=0), start=1):
                checked = index
                if cancel.is_set():
                    raise TaskCancelled()
                try:
                    category = classifier.classify(path)
                    size = path.stat().st_size
                except OSError:
                    errors += 1
                    continue
                except Exception:
                    errors += 1
                    continue
                counts[category][0] += 1
                counts[category][1] += size
                if len(rows) < 1500:
                    rows.append((category, str(path.relative_to(folder)), self._human_size(size)))
                if index % 250 == 0:
                    self._post_progress(events, f"Scanned {index:,} files…")
            total = sum(value[0] for value in counts.values())
            return {
                "rows": rows, "counts": counts, "total": total,
                "checked": checked, "errors": errors, "folder": folder,
            }

        def done(result):
            self.total_files_var.set(f"{result['checked']:,}")
            self.issue_count_var.set(f"{result['errors']:,}")
            self.move_count_var.set("—")
            summary = (
                f"Checked {result['checked']:,} files in {result['folder']}: "
                f"{result['total']:,} classified, {result['errors']:,} could not be read."
            )
            self._set_results_headings("Category", "File path", "File size")
            self._show_results(result["rows"], summary, "Scan results — category", total_rows=result["total"])
            self.current_preview = None
            self.apply_button.configure(state="disabled")
            self.status_var.set("Scan complete. No files were changed.")
            if starting_page == "Dashboard" and self._active_page == starting_page:
                self._show_page("Organize")

        self._start_task("Scanning folder…", task, done, cancellable=True)

    # -------------------------------------------------------------- preview

    def _preview(self) -> None:
        starting_page = self._active_page
        try:
            folder = check_safe_target(self._selected_folder())
        except Exception as exc:
            messagebox.showerror("Cannot preview this folder", str(exc), parent=self.root)
            return
        recursive = self.recursive_var.get()

        def task(cancel, events):
            classifier = self._classifier()
            count = 0

            def candidate_stream():
                nonlocal count
                for path in iter_candidates(folder, self.cfg, recursive=recursive):
                    if cancel.is_set():
                        raise TaskCancelled()
                    count += 1
                    if count % 250 == 0:
                        self._post_progress(events, f"Analyzing {count:,} files…")
                    yield path

            moves, errors = plan_moves(folder, candidate_stream(), classifier, self.cfg)
            if cancel.is_set():
                raise TaskCancelled()
            # Keep only the rows the UI can display. The full move plan remains
            # available for Apply, but avoid a second full-size list of strings.
            rows = []
            action_counts = defaultdict(int)
            for move in moves:
                action_counts[move.action] += 1
                if len(rows) < 1500:
                    rows.append((move.action, str(move.src.relative_to(folder)), str(move.dest.relative_to(folder))))
            return {"folder": folder, "moves": moves, "errors": errors, "rows": rows, "scanned": count, "action_counts": action_counts, "recursive": recursive}

        def done(result):
            self.current_preview = result
            self.total_files_var.set(f"{result['scanned']:,}")
            self.move_count_var.set(f"{len(result['moves']):,}")
            self.issue_count_var.set(f"{len(result['errors']):,}")
            counts = ", ".join(f"{key}: {value}" for key, value in sorted(result["action_counts"].items())) or "No changes needed"
            summary = f"{result['scanned']:,} files checked · {len(result['moves']):,} proposed moves · {len(result['errors']):,} issues · {counts}"
            self._set_results_headings("Action", "Current location", "New location")
            self._show_results(result["rows"], summary, "Sorting preview", total_rows=len(result["moves"]))
            try:
                selected_folder_now = self._selected_folder().resolve()
            except (OSError, RuntimeError, ValueError):
                selected_folder_now = None
            selection_still_matches = (
                selected_folder_now == result["folder"]
                and self.recursive_var.get() == result["recursive"]
            )
            if not selection_still_matches:
                self.current_preview = None
                self.apply_button.configure(state="disabled")
                self.status_var.set("The folder or subfolder setting changed during preview. Run preview again.")
                return
            self.apply_button.configure(state="normal" if result["moves"] else "disabled")
            self.status_var.set("Preview ready. Review the destinations before applying any moves.")
            if starting_page == "Dashboard" and self._active_page == starting_page:
                self._show_page("Organize")

        self._start_task("Preparing a safe preview…", task, done, cancellable=True)

    def _apply_preview(self) -> None:
        preview = self.current_preview
        if not preview or not preview["moves"]:
            messagebox.showinfo("Nothing to apply", "Create a preview with proposed moves first.", parent=self.root)
            return
        moves = preview["moves"]
        question = (
            f"Apply {len(moves):,} proposed file move(s) in:\n\n{preview['folder']}\n\n"
            "YaraSort will not overwrite or delete files. Each successful move will be recorded for restore.\n\nContinue?"
        )
        if not messagebox.askyesno("Confirm file changes", question, icon="warning", parent=self.root):
            return

        def task(_cancel, _events):
            with Journal() as journal:
                result = apply_moves(moves, journal)
                run_id = journal.run_id
            return {"result": result, "run_id": run_id}

        def done(result):
            totals = result["result"]
            self.current_preview = None
            self.apply_button.configure(state="disabled")
            self.status_var.set(
                f"Finished: moved {totals['moved']:,}, skipped {totals['skipped']:,}, "
                f"changed {totals.get('changed', 0):,}, failed {totals['failed']:,}."
            )
            report_lines = [
                f"Moved: {totals['moved']:,}",
                f"Skipped: {totals['skipped']:,}",
                f"Changed since preview: {totals.get('changed', 0):,}",
                f"Failed: {totals['failed']:,}",
            ]
            if result["run_id"]:
                report_lines.append(f"Restore run ID: {result['run_id']}")
            details = list(totals.get("failure_details", []))
            if totals.get("failed", 0) > len(details) and details:
                details.append(f"Only the first {len(details)} failure(s) are shown. See the CLI output or logs for additional details.")
            heading = "Sorting completed" if totals["failed"] == 0 else "Sorting completed with issues"
            summary = (
                "All proposed moves were completed."
                if totals["failed"] == 0 and totals["skipped"] == 0 and totals.get("changed", 0) == 0
                else "Review the results below. Files that could not be moved were left at their original locations whenever the operation failed safely."
            )
            self._show_operation_report(
                "Sorting results",
                heading,
                summary,
                report_lines + (["", "Move errors:"] + details if details else []),
            )
            self._refresh_history()

        self._start_task("Applying reviewed file moves…", task, done, cancellable=False)

    # ----------------------------------------------------------- duplicates

    def _find_duplicates(self) -> None:
        starting_page = self._active_page
        try:
            folder = check_safe_target(self._selected_folder())
        except Exception as exc:
            messagebox.showerror("Cannot scan this folder", str(exc), parent=self.root)
            return
        # Match `yarasort dupes`: duplicate review searches subfolders by
        # default, independently from the sorting recursion preference.
        recursive = self.duplicate_recursive_var.get()

        def task(cancel, events):
            def progress(count):
                self._post_progress(events, f"Checking duplicate candidates… {count:,} file checks")

            try:
                result = find_duplicate_groups(
                    lambda: iter_candidates(folder, self.cfg, recursive=recursive, min_age=0, skip_managed=False),
                    min_size=1,
                    cancelled=cancel.is_set,
                    progress=progress,
                )
            except InterruptedError:
                raise TaskCancelled()

            rows = []
            duplicate_items = 0
            for size, paths in result["groups"]:
                duplicate_items += len(paths)
                for index, path in enumerate(paths):
                    if len(rows) < 1500:
                        rows.append((f"Duplicate {index + 1}/{len(paths)}", str(path.relative_to(folder)), self._human_size(size)))
            return {
                "rows": rows,
                "scanned": result["scanned"],
                "wasted": result["wasted"],
                "group_count": len(result["groups"]),
                "duplicate_items": duplicate_items,
                "errors": result["errors"],
            }

        def done(result):
            self.current_preview = None
            self.apply_button.configure(state="disabled")
            summary = (
                f"Checked {result['scanned']:,} files · {result['group_count']:,} duplicate group(s) · "
                f"{self._human_size(result['wasted'])} potentially reclaimable · "
                f"{result['errors']:,} file inspection issue(s). Nothing was deleted."
            )
            self._set_results_headings("Duplicate group", "File path", "File size")
            self._show_results(result["rows"], summary, "Duplicate files — review only", total_rows=result["duplicate_items"])
            self.total_files_var.set(f"{result['scanned']:,}")
            self.move_count_var.set("—")
            self.issue_count_var.set(f"{result['errors']:,}")
            self.status_var.set("Duplicate scan complete. Files were not changed or deleted.")
            if starting_page == "Dashboard" and self._active_page == starting_page:
                self._show_page("Organize")

        self._start_task("Finding identical files…", task, done, cancellable=True)

    @staticmethod
    def _human_size(size: int) -> str:
        value = float(size)
        for unit in ("B", "KB", "MB", "GB", "TB"):
            if value < 1024 or unit == "TB":
                return f"{int(value)} {unit}" if unit == "B" else f"{value:.1f} {unit}"
            value /= 1024
        return f"{value:.1f} TB"

    # --------------------------------------------------------------- history

    def _refresh_history(self) -> None:
        """Refresh history off-thread without locking navigation or file actions."""
        if not hasattr(self, "history_tree"):
            return
        if self._busy or self._history_loading:
            self._history_dirty = True
            return
        self._history_loading = True
        self._history_dirty = False
        self._clear_tree(self.history_tree)
        self._clear_tree(self.undo_tree)
        result_queue = queue.Queue(maxsize=1)

        def worker():
            try:
                result_queue.put((list_runs(), None))
            except Exception as exc:
                result_queue.put((None, exc))

        threading.Thread(target=worker, name="yarasort-history-reader", daemon=True).start()
        self.status_var.set("Refreshing move history in the background…")

        def poll_result():
            self._history_poll_after = None
            if self._destroying or not self.root.winfo_exists():
                self._history_loading = False
                return
            try:
                runs, error = result_queue.get_nowait()
            except queue.Empty:
                self._history_poll_after = self.root.after(50, poll_result)
                return

            self._history_loading = False
            if error is not None:
                self._history_dirty = True
                self.status_var.set("Could not refresh move history.")
                messagebox.showerror("Move history", str(error), parent=self.root)
                return

            refresh_again = self._history_dirty
            visible_runs = runs[-500:]
            self._history_run_cache = {run["run_id"]: run for run in visible_runs}
            rows = [
                (run["run_id"], run["moves"], "Restored" if run["undone"] else "Available", run["run_id"])
                for run in reversed(visible_runs)
            ]
            self._populate_history_tree(rows)
            available = sum(1 for run in runs if not run["undone"])
            self.history_count_var.set(str(available))
            self.undo_button.configure(state="disabled")
            if self.status_var.get().startswith("Refreshing move history"):
                self.status_var.set("Ready. Move history loaded.")
            if len(runs) > 500:
                self.status_var.set(f"Showing the latest 500 of {len(runs):,} history runs. Older runs remain available through the CLI.")
            if refresh_again and not self._busy:
                self.root.after_idle(self._refresh_history)

        self._history_poll_after = self.root.after(40, poll_result)

    def _populate_history_tree(self, rows, batch_size: int = 75) -> None:
        tree = self.history_tree
        key = id(tree)
        self._cancel_tree_population(key)
        generation = self._tree_population_generation.get(key, 0) + 1
        self._tree_population_generation[key] = generation
        index = 0

        def insert_batch():
            nonlocal index
            self._tree_population_after.pop(key, None)
            if generation != self._tree_population_generation.get(key):
                return
            try:
                if not tree.winfo_exists():
                    return
                end = min(index + batch_size, len(rows))
                for run_id, moves, status, iid in rows[index:end]:
                    tree.insert("", "end", iid=iid, values=(run_id, moves, status))
                index = end
                if index < len(rows):
                    self._tree_population_after[key] = self.root.after(1, insert_batch)
            except tk.TclError:
                self._tree_population_after.pop(key, None)
                return

        self._tree_population_after[key] = self.root.after_idle(insert_batch)

    def _on_history_select(self) -> None:
        selected = self.history_tree.selection()
        if not selected:
            self.undo_button.configure(state="disabled")
            return
        item = self.history_tree.item(selected[0])
        status = item["values"][2] if item.get("values") else ""
        self.undo_button.configure(state="normal" if status == "Available" else "disabled")

    def _selected_run(self):
        selected = self.history_tree.selection()
        if not selected:
            messagebox.showinfo("Choose a run", "Select an available run from the history list first.", parent=self.root)
            return None
        run = self._history_run_cache.get(selected[0])
        if run is None:
            raise LookupError("selected run is no longer in the loaded history; refresh history and try again")
        return run

    def _preview_undo(self) -> None:
        try:
            run = self._selected_run()
            if run is None:
                return
        except Exception as exc:
            messagebox.showerror("Cannot preview restore", str(exc), parent=self.root)
            return

        def task(_cancel, _events):
            return {"run": run, "results": undo_run(run, apply=False)}

        def done(data):
            self._clear_tree(self.undo_tree)
            counts = defaultdict(int)
            rows = []
            for index, (status, src, dst) in enumerate(data["results"]):
                counts[status] += 1
                if index < 1500:
                    rows.append((status, str(dst), str(src)))
            self._populate_tree(self.undo_tree, rows, batch_size=75)
            summary = ", ".join(f"{key}: {value}" for key, value in sorted(counts.items())) or "No entries in this run"
            suffix = f" Showing first 1,500 of {len(data['results']):,} entries." if len(data["results"]) > 1500 else ""
            self.status_var.set(f"Restore preview for {data['run']['run_id']}: {summary}.{suffix} No files were changed.")

        self._start_task("Preparing restore preview…", task, done, cancellable=False)

    def _apply_undo(self) -> None:
        try:
            run = self._selected_run()
            if run is None:
                return
        except Exception as exc:
            messagebox.showerror("Cannot restore run", str(exc), parent=self.root)
            return
        if not messagebox.askyesno("Confirm restore", f"Restore files from run {run['run_id']}?\n\nFiles will return to their original locations where those locations are available.", icon="warning", parent=self.root):
            return

        def task(_cancel, _events):
            return {"run": run, "results": undo_run(run, apply=True)}

        def done(data):
            counts = defaultdict(int)
            for status, _src, _dst in data["results"]:
                counts[status] += 1
            summary = ", ".join(f"{key}: {value}" for key, value in sorted(counts.items())) or "No entries"
            self.status_var.set(f"Restore finished: {summary}.")
            problem_rows = [item for item in data["results"] if item[0] != "restore"]
            details = []
            for status, original, current in problem_rows[:50]:
                explanation = {
                    "blocked": "Original path is already occupied; nothing was overwritten.",
                    "missing": "The moved file is no longer at its recorded destination.",
                    "failed": "The filesystem refused the restore operation.",
                }.get(status, "Restore did not complete.")
                details.append(
                    f"{status.upper()}: {original.name}\n  Current: {current}\n  Original: {original}\n  {explanation}"
                )
            if len(problem_rows) > len(details):
                details.append(f"Showing the first {len(details)} of {len(problem_rows):,} unsuccessful restore entries.")
            self._show_operation_report(
                "Restore results",
                "Restore finished",
                "Review the restore results below. Blocked or failed files were not overwritten.\n\n" + summary,
                details,
            )
            self._refresh_history()

        self._start_task("Restoring selected files…", task, done, cancellable=False)

    # --------------------------------------------------------------- settings

    def _open_config(self) -> None:
        path = find_config(self.config_path)
        if path is None:
            messagebox.showinfo("No custom config", "YaraSort is using its built-in defaults. Create a config file first.", parent=self.root)
            return
        try:
            import subprocess
            subprocess.Popen(["xdg-open", str(path)])
        except (OSError, FileNotFoundError) as exc:
            messagebox.showerror("Could not open config", f"Open this file manually:\n{path}\n\n{exc}", parent=self.root)

    def _create_config(self) -> None:
        if find_config(self.config_path) is not None:
            messagebox.showinfo("Config already exists", f"A config file is already in use:\n{find_config(self.config_path)}", parent=self.root)
            return
        target = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "yarasort" / "config.toml"
        created = False
        try:
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            # TOML config can contain local watch paths and custom rule paths.
            # Keep the YaraSort config directory and new file private by default.
            os.chmod(target.parent, 0o700)
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            created = True
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(DEFAULT_CONFIG_TOML)
                handle.flush()
                os.fsync(handle.fileno())
        except FileExistsError:
            messagebox.showinfo("Config already exists", str(target), parent=self.root)
            return
        except OSError as exc:
            if created:
                try:
                    target.unlink(missing_ok=True)
                except OSError:
                    pass
            messagebox.showerror("Could not create config", str(exc), parent=self.root)
            return
        messagebox.showinfo("Config created", f"Default settings saved to:\n{target}\n\nRestart YaraSort to load the new config.", parent=self.root)


def main(argv: Optional[list[str]] = None, config_path: Optional[Path] = None) -> int:
    """Launch the desktop app. Tkinter is part of Python's standard library."""
    if tk is None:
        print(
            "YaraSort GUI needs Tkinter. On Debian/Ubuntu, install it with:\n"
            "  sudo apt install python3-tk\n"
            "Then launch again with: yarasort gui",
            file=sys.stderr,
        )
        return 1

    parser = argparse.ArgumentParser(prog="yarasort-gui", description="Open the YaraSort desktop interface.")
    parser.add_argument("--config", type=Path, help="use this TOML configuration file")
    args = parser.parse_args(argv if argv is not None else [])
    selected_config = config_path or args.config
    try:
        root = tk.Tk()
        YaraSortApp(root, selected_config)
        root.mainloop()
        return 0
    except tk.TclError as exc:
        print(f"Could not start the YaraSort window: {exc}", file=sys.stderr)
        if "DISPLAY" in str(exc) or "display" in str(exc).lower():
            print("A graphical desktop session is required to use the GUI.", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"Could not start YaraSort: {exc}", file=sys.stderr)
        return 1


def console_main() -> int:
    """Console-script entry point for ``yarasort-gui``."""
    return main(sys.argv[1:])


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(console_main())
