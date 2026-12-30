"""Desktop UI regression checks (run with a display, e.g. xvfb-run)."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock
import time
from pathlib import Path

PROJECT_SRC = Path(__file__).resolve().parents[1] / "src"
if str(PROJECT_SRC) not in sys.path:
    sys.path.insert(0, str(PROJECT_SRC))

try:
    import yara  # noqa: F401
except ImportError:  # UI controls do not require real YARA classification.
    class _FakeRules:
        def match(self, **_kwargs):
            return []

        def __iter__(self):
            return iter(())

    _yara_stub = types.ModuleType("yara")
    _yara_stub.Error = type("Error", (Exception,), {})
    _yara_stub.compile = lambda **_kwargs: _FakeRules()
    _yara_stub.__yarasort_test_stub__ = True
    sys.modules["yara"] = _yara_stub

from yarasort import gui


class DesktopGuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if gui.tk is None:
            raise unittest.SkipTest("Tkinter is not installed")
        try:
            probe = gui.tk.Tk()
            probe.withdraw()
            probe.destroy()
        except gui.tk.TclError:
            raise unittest.SkipTest("A graphical display is required; run with xvfb-run")

    def setUp(self):
        # Keep each test's appearance preferences isolated and deterministic.
        self._prefs_temp = tempfile.TemporaryDirectory()
        self._prefs_env = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": self._prefs_temp.name})
        self._prefs_env.start()
        self.root = gui.tk.Tk()
        self.root.withdraw()
        self.app = gui.YaraSortApp(self.root)
        self.root.update_idletasks()
        self.root.update()
        # Startup history lookup is intentionally asynchronous. Let it finish
        # so tests start from a settled, idle desktop window.
        for _ in range(50):
            if not self.app._busy and not self.app._history_loading:
                break
            self.root.update()
            time.sleep(0.01)

    def tearDown(self):
        try:
            self.app._on_root_destroy(None)
            self.root.destroy()
        except gui.tk.TclError:
            pass
        finally:
            self._prefs_env.stop()
            self._prefs_temp.cleanup()

    @staticmethod
    def _walk(widget):
        yield widget
        try:
            children = widget.winfo_children()
        except gui.tk.TclError:
            children = []
        for child in children:
            yield from DesktopGuiTests._walk(child)

    def test_rounded_button_invokes_and_respects_disabled_state(self):
        calls = []
        button = self.app._button(self.root, "Test action", "primary", lambda: calls.append("called"))
        button.invoke()
        self.assertEqual(calls, ["called"])
        button.configure(state="disabled")
        self.assertIn(str(button.cget("takefocus")).lower(), ("0", "false"))
        button.invoke()
        self.assertEqual(calls, ["called"])
        button.configure(state="normal")
        self.assertIn(str(button.cget("takefocus")).lower(), ("1", "true"))

    def test_button_width_grows_with_larger_text_scale(self):
        button = self.app._button(self.root, "Long accessibility label", "secondary", lambda: None)
        before = int(button.cget("width"))
        self.app._set_text_scale("175%")
        after = int(button.cget("width"))
        self.assertGreater(after, before)

    def test_large_text_keeps_long_pages_scrollable(self):
        self.root.deiconify()
        self.app._show_page("Settings")
        self.app._set_text_scale("175%")
        self.root.update_idletasks()
        self.root.update()
        region = self.app.content_canvas.bbox("all")
        self.assertIsNotNone(region)
        self.assertGreater(region[3], self.app.content_canvas.winfo_height())
        self.assertEqual(self.app.content_scrollbar.winfo_manager(), "pack")

    def test_gui_preferences_persist_validated_values_with_private_permissions(self):
        from unittest import mock

        with tempfile.TemporaryDirectory() as raw:
            with mock.patch.dict("os.environ", {"XDG_CONFIG_HOME": raw}):
                gui.save_gui_preferences("Dark", "150%")
                self.assertEqual(gui.load_gui_preferences(), {"theme": "Dark", "text_size": "150%"})
                path = gui.gui_preferences_path()
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                path.write_text('{"theme":"Purple","text_size":"999%"}', encoding="utf-8")
                self.assertEqual(gui.load_gui_preferences(), {"theme": "Light", "text_size": "100%"})

    def test_saved_theme_and_text_size_are_restored_on_next_launch(self):
        from unittest import mock

        with tempfile.TemporaryDirectory() as raw:
            with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": raw}):
                gui.save_gui_preferences("Dark", "150%")
                env = os.environ.copy()
                project_root = Path(__file__).resolve().parents[1]
                env["PYTHONPATH"] = os.pathsep.join((str(project_root / "src"), str(project_root / "tests")))
                code = "\n".join((
                    "import test_gui",
                    "import tkinter as tk",
                    "from yarasort.gui import YaraSortApp",
                    "root = tk.Tk()",
                    "root.withdraw()",
                    "app = YaraSortApp(root)",
                    "print(app.theme_var.get() + '|' + app.text_size_var.get())",
                    "try:",
                    "    root.destroy()",
                    "except tk.TclError:",
                    "    pass",
                ))
                result = subprocess.run(
                    [sys.executable, "-c", code],
                    cwd=project_root,
                    env=env,
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertIn("Dark|150%", result.stdout)

    def test_theme_and_text_size_selectors_update_application(self):
        self.app.theme_selector._choose("Dark")
        self.assertEqual(self.app.theme_var.get(), "Dark")
        self.assertEqual(self.app.colors["bg"], "#0f1724")
        self.app.scale_selector._choose("150%")
        self.assertEqual(self.app.text_size_var.get(), "150%")
        self.assertEqual(self.app._font_scale, 1.5)
        self.app.settings_theme_selector._choose("Light")
        self.assertEqual(self.app.theme_var.get(), "Light")

    def test_scrollbars_use_theme_aware_styles(self):
        self.assertEqual(self.app.content_scrollbar.cget("style"), "Vertical.TScrollbar")
        self.app._set_theme("Dark")
        self.assertEqual(self.app.style.lookup("Vertical.TScrollbar", "lightcolor"), self.app.colors["panel2"])
        self.assertEqual(self.app.style.lookup("Vertical.TScrollbar", "darkcolor"), self.app.colors["panel2"])
        self.assertEqual(
            self.app.style.lookup("Vertical.TScrollbar", "background", ("disabled",)),
            self.app.colors["panel2"],
        )
        outer, tree = self.app._make_tree(self.root, ("source", "destination"), ("Source", "Destination"))
        scrollbars = [widget for widget in self._walk(outer) if isinstance(widget, gui.ttk.Scrollbar)]
        self.assertEqual({widget.cget("style") for widget in scrollbars}, {"Vertical.TScrollbar", "Horizontal.TScrollbar"})

    def test_dashboard_cards_have_rounded_panel_surfaces(self):
        self.root.deiconify()
        self.root.update_idletasks()
        self.root.update()
        self.assertGreaterEqual(len(self.app.stat_cards), 4)
        self.assertTrue(all(isinstance(card, gui.RoundedPanel) for card in self.app.stat_cards))
        panel = self.app.stat_cards[0]
        self.root.update()
        self.assertTrue(hasattr(panel, "_canvas"))
        self.assertGreaterEqual(panel._canvas.winfo_width(), 20)

    def test_responsive_layout_reflows_metrics_and_navigation(self):
        self.root.deiconify()
        self.root.geometry("860x620")
        self.root.update_idletasks()
        self.root.update()
        time.sleep(0.12)
        self.root.update()
        self.assertEqual(self.app._responsive_mode, "compact")
        self.assertEqual(self.app._nav_buttons["Dashboard"].text, "Home")
        self.assertEqual(self.app.stat_cards[2].grid_info()["row"], 1)

        self.root.geometry("1200x760")
        self.root.update_idletasks()
        self.root.update()
        time.sleep(0.12)
        self.root.update()
        self.assertEqual(self.app._responsive_mode, "wide")
        self.assertEqual(self.app._nav_buttons["Dashboard"].text, "Dashboard")
        self.assertEqual(self.app.stat_cards[2].grid_info()["row"], 0)

    def test_shape_rendering_is_fast_enough_for_interactive_resizing(self):
        started = time.perf_counter()
        image = gui._rounded_rect_png(1200, 300, "#ffffff", "#dfe6ef", 12)
        elapsed = time.perf_counter() - started
        self.assertTrue(image.startswith(b"\x89PNG"))
        self.assertLess(elapsed, 0.20)

    def test_shape_cache_is_bounded_for_low_memory_desktops(self):
        for width in range(48, 120):
            color = f"#{width:02x}{(width * 3) % 256:02x}{(width * 7) % 256:02x}"
            self.app._shape_photo((width, 32, color, color, 6))
        self.assertLessEqual(len(self.app._shape_image_cache), 48)

    def test_helper_text_wrap_width_tracks_compact_window_resizing(self):
        self.root.deiconify()
        self.root.geometry("860x620+20+20")
        for _ in range(20):
            self.root.update_idletasks()
            self.root.update()
            time.sleep(0.01)
        self.assertEqual(self.app._responsive_mode, "compact")
        first_width = int(self.app.recursive_help_label.cget("wraplength"))
        self.root.geometry("820x620+20+20")
        for _ in range(20):
            self.root.update_idletasks()
            self.root.update()
            time.sleep(0.01)
        second_width = int(self.app.recursive_help_label.cget("wraplength"))
        self.assertLess(second_width, first_width)
        self.assertLess(second_width, 700)

    def test_button_hover_redraw_is_deferred_to_keep_input_responsive(self):
        button = self.app._button(self.root, "Deferred redraw", "secondary", lambda: None)
        self.root.update_idletasks()
        self.root.update()
        calls = []
        button._draw_after = None
        button._draw = lambda: calls.append("draw")
        button._on_enter(None)
        self.assertEqual(calls, [])
        self.assertIsNotNone(button._draw_after)
        self.root.update()
        self.assertEqual(calls, [])
        time.sleep(0.07)
        self.root.update()
        self.assertEqual(calls, ["draw"])

    def test_large_table_population_yields_to_tk_event_loop(self):
        outer, tree = self.app._make_tree(self.root, ("name",), ("Name",), height=8)
        outer.pack(fill="both", expand=True)
        rows = [(f"file-{index}",) for index in range(500)]
        self.app._populate_tree(tree, rows, batch_size=50)
        timer_fired = []
        self.root.after(0, lambda: timer_fired.append(len(tree.get_children())))
        self.root.update()
        self.assertTrue(timer_fired)
        # The event loop gets an opportunity to run between insertion batches.
        # Depending on host speed, another 1 ms batch may also fire in update().
        self.assertLessEqual(timer_fired[0], 50)
        for _ in range(60):
            if len(tree.get_children()) == len(rows):
                break
            self.root.update()
            time.sleep(0.01)
        self.assertEqual(len(tree.get_children()), len(rows))

    def test_panel_has_inset_content_to_preserve_rounded_corners(self):
        card = self.app._rounded_panel(self.root, padding=12, surface="panel", radius=12)
        card.pack(fill="x")
        self.root.update_idletasks()
        self.root.update()
        self.assertIs(card.content.master, card)
        self.assertIs(card._canvas.master, card)
        self.assertEqual(card.content.winfo_manager(), "pack")

    def test_global_event_bindings_are_removed_when_app_closes(self):
        bindings = list(self.app._global_bindings)
        self.assertTrue(bindings)
        self.app._on_root_destroy(None)
        self.assertEqual(self.app._global_bindings, [])
        for _sequence, func_id in bindings:
            self.assertNotIn(func_id, self.root._tclCommands or [])

    def test_history_refresh_does_not_lock_navigation(self):
        self.app._refresh_history()
        self.assertTrue(self.app._history_loading)
        self.assertFalse(self.app._busy)
        self.app._show_page("Settings")
        self.assertEqual(self.app._active_page, "Settings")
        for _ in range(50):
            self.root.update()
            if not self.app._history_loading:
                break
            time.sleep(0.01)
        self.assertFalse(self.app._history_loading)
        self.assertEqual(self.app.status_var.get(), "Ready. Move history loaded.")

    def test_selector_uses_thematic_popup_instead_of_native_menu(self):
        self.app.theme_selector._popup()
        self.root.update_idletasks()
        self.root.update()
        popup = self.app.theme_selector._menu
        self.assertIsInstance(popup, gui.tk.Toplevel)
        labels = [child for child in self._walk(popup) if isinstance(child, gui.tk.Label)]
        self.assertEqual([label.cget("text").strip() for label in labels], ["✓  Light", "Dark"])
        self.app.theme_selector.close_popup()

    def test_selector_popup_closes_when_main_window_resizes(self):
        self.root.deiconify()
        self.root.update_idletasks()
        self.root.update()
        self.app.theme_selector._popup()
        self.root.update_idletasks()
        self.root.update()
        self.assertIsNotNone(self.app.theme_selector._menu)
        width = max(700, self.root.winfo_width() - 50)
        height = max(520, self.root.winfo_height() - 40)
        self.root.geometry(f"{width}x{height}")
        self.root.update_idletasks()
        self.root.update()
        self.assertIsNone(self.app.theme_selector._menu)

    def test_selector_ignores_transient_unmap_while_window_is_normal(self):
        self.root.deiconify()
        self.root.update_idletasks()
        self.root.update()
        self.app.theme_selector._popup()
        self.root.update_idletasks()
        self.root.update()
        self.assertIsNotNone(self.app.theme_selector._menu)
        self.app._on_root_unmap(types.SimpleNamespace(widget=self.root))
        self.assertIsNotNone(self.app.theme_selector._menu)
        for _ in range(25):
            self.root.update()
            time.sleep(0.01)
        self.assertEqual(self.root.state(), "normal")
        self.assertIsNotNone(self.app.theme_selector._menu)
        self.app.theme_selector.close_popup()

    def test_selector_popup_closes_when_clicking_outside(self):
        self.root.deiconify()
        self.root.update_idletasks()
        self.root.update()
        self.app.theme_selector._popup()
        self.root.update_idletasks()
        self.root.update()
        self.assertIsNotNone(self.app.theme_selector._menu)
        self.root.event_generate("<Button-1>", x=25, y=25)
        self.root.update_idletasks()
        self.root.update()
        self.assertIsNone(self.app.theme_selector._menu)

    def test_rounded_control_art_has_transparent_antialiased_corners(self):
        photo = self.app._shape_photo((48, 32, "#315fce", "#315fce", 6))
        self.assertEqual((photo.width(), photo.height()), (48, 32))
        self.assertTrue(photo.transparency_get(0, 0))
        # A point well inside the flat edge must be opaque.
        self.assertFalse(photo.transparency_get(24, 0))


    def test_folder_picker_controls_are_unregistered_after_close(self):
        before = len(self.app._custom_controls)
        with tempfile.TemporaryDirectory() as raw:
            self.app._open_folder_picker(Path(raw))
            self.root.update_idletasks()
            self.root.update()
            dialogs = [child for child in self.root.winfo_children() if isinstance(child, gui.tk.Toplevel)]
            self.assertTrue(dialogs)
            dialogs[-1].destroy()
            self.root.update_idletasks()
            self.root.update()
        self.assertEqual(len(self.app._custom_controls), before)
        # This previously raised TclError because the registry retained
        # Canvas controls whose Tcl commands had already been destroyed.
        self.app._set_theme("Dark")
        self.assertEqual(self.app.theme_var.get(), "Dark")

    def test_result_dialog_controls_are_unregistered_after_close(self):
        before = len(self.app._custom_controls)
        self.app._show_operation_report("Test report", "Test complete", "No files changed.")
        self.root.update_idletasks()
        self.root.update()
        dialogs = [child for child in self.root.winfo_children() if isinstance(child, gui.tk.Toplevel)]
        self.assertTrue(dialogs)
        dialogs[-1].destroy()
        self.root.update_idletasks()
        self.root.update()
        self.assertEqual(len(self.app._custom_controls), before)
        self.app._set_theme("Light")
        self.assertEqual(self.app.theme_var.get(), "Light")

    def test_navigation_remains_available_while_background_task_runs(self):
        self.app._set_busy(True, "Scanning test folder…")
        self.assertEqual(self.app.scan_button._button_state, "disabled")
        self.assertNotEqual(self.app._nav_buttons["Settings"]._button_state, "disabled")
        self.app._show_page("Settings")
        self.assertEqual(self.app._active_page, "Settings")
        self.app._set_busy(False)
        self.assertEqual(self.app.scan_button._button_state, "normal")

    def test_folder_change_invalidates_reviewed_preview(self):
        self.app.current_preview = {"folder": Path("/tmp/old"), "recursive": False, "moves": [object()]}
        self.app.apply_button.configure(state="normal")
        with tempfile.TemporaryDirectory() as raw:
            self.app.folder_var.set(str(Path(raw)))
        self.assertIsNone(self.app.current_preview)
        self.assertEqual(self.app.apply_button._button_state, "disabled")
        self.assertIn("Create a new preview", self.app.result_summary.cget("text"))

    def test_recursive_option_change_invalidates_reviewed_preview(self):
        self.app.current_preview = {"folder": Path("/tmp/old"), "recursive": False, "moves": [object()]}
        self.app.apply_button.configure(state="normal")
        self.app.recursive_var.set(not self.app.recursive_var.get())
        self.assertIsNone(self.app.current_preview)
        self.assertEqual(self.app.apply_button._button_state, "disabled")

    def test_preview_that_finishes_for_a_changed_selection_cannot_be_applied(self):
        with tempfile.TemporaryDirectory() as first, tempfile.TemporaryDirectory() as second:
            captured = {}
            original_start_task = self.app._start_task
            self.app._start_task = lambda title, task, on_success, cancellable=True: captured.update(on_success=on_success)
            try:
                self.app.folder_var.set(first)
                self.app._preview()
                self.app.folder_var.set(second)
                fake_result = {
                    "folder": Path(first).resolve(),
                    "moves": [object()],
                    "errors": [],
                    "rows": [],
                    "scanned": 1,
                    "action_counts": {"move": 1},
                    "recursive": self.app.recursive_var.get(),
                }
                captured["on_success"](fake_result)
            finally:
                self.app._start_task = original_start_task
            self.assertIsNone(self.app.current_preview)
            self.assertEqual(self.app.apply_button._button_state, "disabled")
            self.assertIn("changed during preview", self.app.status_var.get())

    def test_restore_report_includes_blocked_file_paths(self):
        import unittest.mock as mock
        original = Path("/tmp/original/report.pdf")
        current = Path("/tmp/current/report.pdf")
        captured = {}
        self.app._selected_run = lambda: {"run_id": "test-run", "path": Path("/tmp/test-run.jsonl")}
        with mock.patch.object(gui.messagebox, "askyesno", return_value=True), \
             mock.patch.object(self.app, "_start_task", side_effect=lambda title, task, done, cancellable=True: done({"run": self.app._selected_run(), "results": [("blocked", original, current)]})), \
             mock.patch.object(self.app, "_show_operation_report", side_effect=lambda *args: captured.update(args=args)):
            self.app._apply_undo()
        self.assertTrue(captured)
        self.assertIn("blocked", " ".join(captured["args"][3]).lower())
        self.assertIn(str(original), " ".join(captured["args"][3]))
        self.assertIn(str(current), " ".join(captured["args"][3]))

    def test_scan_and_duplicate_results_use_accurate_table_headings(self):
        self.app._set_results_headings("Category", "File path", "File size")
        self.assertEqual(self.app.results_tree.heading("action", "text"), "Category")
        self.assertEqual(self.app.results_tree.heading("source", "text"), "File path")
        self.assertEqual(self.app.results_tree.heading("destination", "text"), "File size")
        self.app._set_results_headings("Duplicate group", "File path", "File size")
        self.assertEqual(self.app.results_tree.heading("action", "text"), "Duplicate group")
        self.app._set_results_headings("Action", "Current location", "New location")
        self.assertEqual(self.app.results_tree.heading("destination", "text"), "New location")


    def test_classifier_compilation_is_cached_until_rule_sources_change(self):
        with tempfile.TemporaryDirectory() as raw:
            rule = Path(raw) / "custom.yar"
            rule.write_text("rule first { condition: true }\n", encoding="utf-8")
            self.app.cfg.extra_rules = [str(rule)]
            self.app._classifier_cache_key = None
            self.app._classifier_cache_value = None
            sentinel = object()
            with mock.patch.object(gui, "Classifier", return_value=sentinel) as factory:
                self.assertIs(self.app._classifier(), sentinel)
                self.assertIs(self.app._classifier(), sentinel)
                self.assertEqual(factory.call_count, 1)
                rule.write_text("rule second { condition: true }\n", encoding="utf-8")
                os.utime(rule, None)
                self.assertIs(self.app._classifier(), sentinel)
                self.assertEqual(factory.call_count, 2)

    def test_shape_cache_is_bounded_by_bytes_as_well_as_entry_count(self):
        for index in range(20):
            color = f"#{index:02x}{(index * 11) % 256:02x}{(index * 19) % 256:02x}"
            self.app._shape_photo((700, 300, color, color, 6))
        self.assertLessEqual(len(self.app._shape_image_cache), gui.SHAPE_CACHE_MAX_ITEMS)
        self.assertLessEqual(self.app._shape_image_cache_bytes, gui.SHAPE_CACHE_MAX_BYTES)

    def test_folder_picker_caps_large_directory_listing(self):
        with tempfile.TemporaryDirectory() as raw:
            folder = Path(raw)
            for name in ("a-folder", "b-folder", "c-folder", "d-folder", "e-folder"):
                (folder / name).mkdir()
            with mock.patch.object(gui, "FOLDER_PICKER_MAX_ROWS", 3):
                self.app._open_folder_picker(folder)
                self.root.update_idletasks()
                self.root.update()
                deadline = time.monotonic() + 3
                found = False
                dialogs = []
                while time.monotonic() < deadline:
                    self.root.update()
                    dialogs = [child for child in self.root.winfo_children() if isinstance(child, gui.tk.Toplevel)]
                    if dialogs:
                        tree_widgets = [
                            widget for widget in self._walk(dialogs[0])
                            if isinstance(widget, gui.ttk.Treeview)
                        ]
                        status_labels = [
                            widget for widget in self._walk(dialogs[0])
                            if isinstance(widget, gui.ttk.Label)
                            and widget.cget("style") == "Info.TLabel"
                        ]
                        status_text = ""
                        if status_labels:
                            variable = status_labels[0].cget("textvariable")
                            try:
                                status_text = str(self.root.getvar(variable)) if variable else ""
                            except gui.tk.TclError:
                                status_text = ""
                        # The tree count directly verifies the hard cap. The
                        # status line is presentation-only and can lag one Tk
                        # idle turn on slower or virtual displays.
                        if tree_widgets and len(tree_widgets[0].get_children()) == 3:
                            found = True
                            break
                    time.sleep(0.02)
                try:
                    self.assertTrue(found, "folder picker did not show the bounded directory list")
                finally:
                    for dialog in dialogs:
                        try:
                            if str(dialog.grab_current()) == str(dialog):
                                dialog.grab_release()
                            dialog.destroy()
                        except gui.tk.TclError:
                            pass

    def test_small_screen_initial_minimum_fits_available_display(self):
        with mock.patch.object(gui.tk.Tk, "winfo_screenwidth", return_value=720), \
             mock.patch.object(gui.tk.Tk, "winfo_screenheight", return_value=500):
            second_root = gui.tk.Tk()
            try:
                app = gui.YaraSortApp(second_root)
                self.assertLessEqual(second_root.minsize()[0], 704)
                self.assertLessEqual(second_root.minsize()[1], 452)
            finally:
                # Let Tk deliver the normal root <Destroy> event so Tcl
                # commands are removed exactly once.
                try:
                    second_root.destroy()
                except gui.tk.TclError:
                    pass

    def test_settings_exposes_effective_processing_and_watch_options(self):
        text = " ".join(
            widget.cget("text")
            for widget in self._walk(self.app._page_frames["Settings"])
            if isinstance(widget, gui.ttk.Label) and widget.cget("text")
        )
        for expected in (
            "Minimum file age before sorting",
            "Skip hidden files and folders",
            "Excluded names/patterns",
            "Extra YARA rule paths",
            "Watch polling interval",
            "Wait for files to settle",
            "Recursive watch",
        ):
            self.assertIn(expected, text)

    def test_create_default_config_uses_private_permissions_and_never_overwrites(self):
        config_path = Path(self._prefs_temp.name) / "yarasort" / "config.toml"
        with mock.patch.object(gui.messagebox, "showinfo") as showinfo:
            self.app._create_config()
            self.assertTrue(config_path.is_file())
            self.assertEqual(config_path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(config_path.parent.stat().st_mode & 0o777, 0o700)
            first_contents = config_path.read_text(encoding="utf-8")
            self.assertEqual(first_contents, gui.DEFAULT_CONFIG_TOML)

            config_path.write_text("# user changed this\n", encoding="utf-8")
            self.app._create_config()
            self.assertEqual(config_path.read_text(encoding="utf-8"), "# user changed this\n")
            self.assertEqual(showinfo.call_count, 2)

    def test_custom_folder_picker_lists_subfolders_and_selects_current_folder(self):
        with tempfile.TemporaryDirectory() as raw:
            folder = Path(raw)
            (folder / "Project Folder").mkdir()
            self.app._open_folder_picker(folder)
            self.root.update_idletasks()
            self.root.update()
            for _ in range(30):
                self.root.update()
                dialogs_now = [child for child in self.root.winfo_children() if isinstance(child, gui.tk.Toplevel)]
                trees_now = [child for child in self._walk(dialogs_now[0]) if isinstance(child, gui.ttk.Treeview)] if dialogs_now else []
                if trees_now and trees_now[0].get_children():
                    break
                time.sleep(0.02)
            dialogs = [child for child in self.root.winfo_children() if isinstance(child, gui.tk.Toplevel)]
            self.assertEqual(len(dialogs), 1)
            dialog = dialogs[0]
            trees = [child for child in self._walk(dialog) if isinstance(child, gui.ttk.Treeview)]
            self.assertEqual(len(trees), 1)
            names = [trees[0].item(item, "text") for item in trees[0].get_children()]
            self.assertIn("Project Folder", names)
            choose = [child for child in self._walk(dialog) if isinstance(child, gui.RoundedButton) and child.text == "Choose this folder"]
            self.assertEqual(len(choose), 1)
            choose[0].invoke()
            self.root.update_idletasks()
            self.assertEqual(Path(self.app.folder_var.get()), folder.resolve())


if __name__ == "__main__":
    unittest.main()
